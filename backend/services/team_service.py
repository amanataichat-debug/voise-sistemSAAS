"""
Сотрудники кабинета (ветка 1811-niche-admin-speed): права, проверка запросов, вход, оплата мест.

Как это устроено:
  * Владелец добавляет сотрудника (имя, email, пароль, разделы). Место стоит TEAM_SEAT_SOM сом за
    TEAM_SEAT_DAYS дней и списывается с кошелька владельца сразу; дальше — фоновый цикл
    start_team_seats_loop продлевает. Не хватило денег / закончился тариф владельца — сотрудник
    выключается и владелец получает сообщение в Telegram-бот агента.
  * Сотрудник входит на той же форме (api/auth.py → authenticate). Токен — данные владельца
    (sub = id владельца) + staff = id сотрудника + stv = версия токена.
  * Каждый запрос с токеном сотрудника проходит middleware app.staff_access_guard: ЗАПРЕЩЕНО ВСЁ,
    чего нет в STAFF_RULES (новый эндпоинт сотруднику закрыт, пока его сюда не добавят). Снимок
    сотрудника (активен ли, версия, права) кэшируется на SNAPSHOT_TTL секунд в воркере.
  * Внутри разрешённых эндпоинтов — точечные запреты: в каталоге сотрудник меняет только позиции
    (не «вопрос-ответ» и не инструкции), в аналитике не видит расходов, /api/users/me не отдаёт ключи.

Voksy Beauty (ветка 2511-beauty): у салона на Beauty-тарифе места ВХОДЯТ в тариф — бесплатно, но не
больше limits.staff тарифа (Beauty Start 3, AI 10, Pro 20; на пробном — лимит тарифа с limits.trial).
Срок места = срок тарифа: цикл продления переносит его на новый срок после оплаты тарифа; тариф
кончился — сотрудник выключается («тариф»), тариф понизили — выключаются самые новые сверх лимита
(«лимит»). Условия — plan_catalog.staff_terms, проверка — pay_seat под блокировкой строки владельца.

Разделы (PERMISSIONS): inbox — чаты, crm — клиенты/задачи/звонки агента, booking — записи,
booking_setup — мастера, график и правила записи, booking_own — свой журнал мастера (Voksy Beauty:
только свои записи, клиенты и заработок, /static/master.html), catalog — каталог, analytics —
аналитика, finance — финансы (выручка, расходы, зарплаты мастеров; бухгалтер и управляющий).
Кошелёк, тарифы, настройки бота, каналы, телефония, голосовой помощник — только владелец.
"""

from __future__ import annotations

import asyncio
import os
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

from backend.core.logging import get_logger

logger = get_logger(__name__)

TEAM_SEAT_SOM = int(os.getenv("TEAM_SEAT_SOM", "150") or 150)
TEAM_SEAT_DAYS = int(os.getenv("TEAM_SEAT_DAYS", "30") or 30)
TEAM_MAX_MEMBERS = int(os.getenv("TEAM_MAX_MEMBERS", "10") or 10)
SNAPSHOT_TTL = 15.0                 # с: смена прав/выключение доходит до других воркеров не дольше
SEEN_EVERY = timedelta(minutes=5)   # как часто обновлять «был в сети»
RENEW_TICK_SECONDS = 1800
MIN_PASSWORD = 6

# ───────────────────────────── разделы ─────────────────────────────

PERMISSIONS: List[Dict[str, str]] = [
    {"key": "inbox", "title": "Чаты с клиентами", "icon": "inbox",
     "hint": "WhatsApp, Telegram и Instagram: читать, отвечать, ставить бота на паузу"},
    {"key": "crm", "title": "Клиенты", "icon": "users",
     "hint": "Карточки клиентов, этапы, задачи, звонки и их записи"},
    {"key": "booking", "title": "Онлайн-запись", "icon": "calendar",
     "hint": "Календарь: записать, перенести, отменить, отметить визит, принять оплату (касса, своя смена)"},
    {"key": "booking_setup", "title": "Мастера и график", "icon": "clock",
     "hint": "Мастера, график работы и правила записи"},
    {"key": "booking_own", "title": "Свой журнал (мастер)", "icon": "user-round",
     "hint": "Только свои записи, клиенты, заработок и статистика — кабинет мастера на телефоне"},
    {"key": "orders", "title": "Заказы", "icon": "shopping-cart",
     "hint": "Заказы клиентов: оформить, собрать, отправить, отметить выдачу"},
    {"key": "catalog", "title": "Каталог", "icon": "package",
     "hint": "Позиции каталога: цены, наличие, фото"},
    {"key": "analytics", "title": "Аналитика", "icon": "chart-column",
     "hint": "Отчёты по обращениям, клиентам и записям — без расходов"},
    {"key": "finance", "title": "Финансы", "icon": "banknote",
     "hint": "Выручка, расходы, зарплаты мастеров и прибыль — для бухгалтера и управляющего"},
    {"key": "activity", "title": "Журнал действий", "icon": "history",
     "hint": "Кто что сделал: записи, переносы, отмены, цены, мастера, сотрудники — для управляющего"},
    {"key": "team", "title": "Сотрудники", "icon": "users",
     "hint": "Включать и выключать вход мастерам, ставить им новый пароль — для управляющего"},
]
PERM_KEYS = tuple(p["key"] for p in PERMISSIONS)
BOOKING_PERMS = ("booking", "booking_setup")
BOOKING_MODULE_PERMS = ("booking", "booking_setup", "booking_own", "activity", "team")   # видны, когда включена запись
MASTER_PERM = "booking_own"     # роль «Мастер»: только свой журнал — ни с чем не совмещается (01.12.2026)
TEAM_PERM = "team"              # управляющий: вкл/выкл и пароль мастерам

# Страница кабинета раздела: меню и нижние вкладки сотрудника, «домашняя» страница после входа
SECTION_PAGES = [
    ("inbox", "/static/inbox.html", "inbox", "Чаты", "Чаттар"),
    ("booking", "/static/booking.html", "calendar", "Записи", "Жазуулар"),
    ("booking_own", "/static/master.html", "user-round", "Мой день", "Менин күнүм"),
    ("orders", "/static/orders.html", "shopping-cart", "Заказы", "Заказдар"),
    ("crm", "/static/start-crm.html", "users", "Клиенты", "Кардарлар"),
    ("catalog", "/static/catalog.html", "package", "Каталог", "Каталог"),
    ("analytics", "/static/analytics.html", "chart-column", "Аналитика", "Аналитика"),
    ("cash", "/static/cash.html", "wallet", "Касса", "Касса"),
    ("finance", "/static/finance.html", "banknote", "Финансы", "Каржы"),
    ("payroll", "/static/payroll.html", "hand-coins", "Зарплата", "Айлык"),
    ("activity", "/static/activity.html", "history", "Журнал действий", "Аракеттер журналы"),
    ("team", "/static/team.html", "users", "Сотрудники", "Кызматкерлер"),
]


def _rule(methods: str, pattern: str, *perms: str):
    return frozenset(methods.split()), re.compile(pattern), frozenset(perms)


# Что можно сотруднику. Пустой набор разделов — любому сотруднику. ВСЁ ОСТАЛЬНОЕ ЗАПРЕЩЕНО.
STAFF_RULES = [
    # — всегда: профиль, ниша, бот для выбора агента, свой пароль —
    _rule("GET", r"^/api/users/me/?$"),
    _rule("GET", r"^/api/business/profile/?$"),
    _rule("GET", r"^/api/agent/list/?$"),
    _rule("GET POST", r"^/api/team/me(/password)?/?$"),
    # управляющий («Сотрудники»): список и вкл/выкл/пароль — только мастерам (проверяет api/team.py)
    _rule("GET", r"^/api/team/?$", "team"),
    _rule("POST", r"^/api/team/[0-9a-fA-F-]{36}/(deactivate|activate|password|send-access)/?$", "team"),
    _rule("GET", r"^/api/push/key/?$"),                                     # уведомления на телефон сотрудника
    _rule("POST", r"^/api/push/(subscribe|unsubscribe|test)/?$"),
    # — чаты —
    _rule("GET POST PUT DELETE", r"^/api/inbox(/.*)?$", "inbox"),
    # — клиенты (CRM): карточки, этапы, задачи, звонки агента —
    _rule("GET POST", r"^/api/agent/contacts/?$", "crm"),
    _rule("GET", r"^/api/agent/contacts/?$", "inbox", "booking", "booking_setup", "orders"),   # поиск клиента
    _rule("GET PUT", r"^/api/agent/contacts/[^/]+/?$", "crm", "inbox"),
    _rule("PATCH", r"^/api/agent/contacts/[^/]+/status/?$", "crm", "inbox"),
    _rule("POST DELETE", r"^/api/agent/contacts/[^/]+/ai-pause/?$", "crm", "inbox"),
    _rule("POST", r"^/api/agent/contacts/[^/]+/tasks/?$", "crm"),
    _rule("GET", r"^/api/agent/pipeline/stages/?$"),                        # названия этапов — любому
    _rule("GET", r"^/api/agent/tasks/?$", "crm"),
    _rule("PUT DELETE", r"^/api/agent/tasks/[^/]+/?$", "crm", "inbox"),
    _rule("GET", r"^/api/agent/calls(/[^/]+)?/?$", "crm"),
    _rule("GET", r"^/api/agent/stats/?$", "crm"),
    # — файлы библиотеки: отправить клиенту из чата, фото позиций каталога —
    _rule("GET", r"^/api/agent/files/?$", "inbox", "catalog"),
    _rule("GET", r"^/api/agent/files/[^/]+(/link)?/?$", "inbox", "catalog", "crm"),
    _rule("POST", r"^/api/agent/files/?$", "catalog"),
    # — каталог (вид записи проверяет сам эндпоинт: сотрудник меняет только позиции каталога) —
    _rule("GET POST", r"^/api/agent/knowledge/?$", "catalog"),
    _rule("PUT DELETE", r"^/api/agent/knowledge/[^/]+/?$", "catalog"),
    _rule("POST", r"^/api/agent/knowledge/(bulk|products/batch|products/import-table|products/import-file|products/import-url|collections/set|collections/rename|import|import/preview)/?$", "catalog"),
    _rule("DELETE", r"^/api/agent/knowledge/gaps/[^/]+/?$", "catalog"),
    # — онлайн-запись —
    _rule("GET", r"^/api/booking/(overview|slots|resources)/?$", "booking", "booking_setup"),
    _rule("POST", r"^/api/booking/bookings/?$", "booking", "booking_setup"),
    _rule("PATCH DELETE", r"^/api/booking/bookings/[^/]+/?$", "booking", "booking_setup"),
    _rule("POST", r"^/api/booking/resources/?$", "booking_setup"),
    _rule("PATCH DELETE", r"^/api/booking/resources/[^/]+/?$", "booking_setup"),
    _rule("PUT", r"^/api/booking/settings/?$", "booking_setup"),
    _rule("GET", r"^/api/booking/prepay/?$", "booking_setup"),
    _rule("POST DELETE", r"^/api/booking/prepay/qr/?$", "booking_setup"),
    _rule("POST", r"^/api/booking/prepay/services/?$", "booking_setup"),
    _rule("GET", r"^/api/booking/link-kit/?$", "booking_setup"),
    _rule("GET PUT", r"^/api/booking/page/?$", "booking_setup"),                 # страница салона (1.5)
    _rule("POST", r"^/api/booking/page/media/?$", "booking_setup"),
    _rule("POST", r"^/api/booking/page/hours/apply/?$", "booking_setup"),
    _rule("DELETE", r"^/api/booking/page/media/[^/]+/?$", "booking_setup"),
    # — заказы (настройки заказов — только владелец: api/orders.py → ensure_owner) —
    _rule("GET POST", r"^/api/orders/?$", "orders"),
    _rule("GET", r"^/api/orders/(products|summary|settings)/?$", "orders"),
    _rule("GET PATCH", r"^/api/orders/[^/]+/?$", "orders"),
    _rule("POST", r"^/api/orders/[^/]+/status/?$", "orders"),
    # — журнал v2: поток обновлений, блоки времени, кабинеты, визиты из нескольких услуг —
    _rule("GET", r"^/api/booking/stream/?$", "booking", "booking_setup", "booking_own"),
    _rule("POST", r"^/api/booking/(blocks|visit-slots|visits)/?$", "booking", "booking_setup"),
    _rule("DELETE", r"^/api/booking/(blocks|visits)/[^/]+/?$", "booking", "booking_setup"),
    _rule("GET", r"^/api/booking/rooms/?$", "booking", "booking_setup"),
    _rule("POST", r"^/api/booking/rooms/?$", "booking_setup"),
    _rule("PATCH DELETE", r"^/api/booking/rooms/[^/]+/?$", "booking_setup"),
    # — лист ожидания (шаг 2.4): администратор ставит клиента в очередь, правит, убирает, предлагает окно —
    _rule("GET POST", r"^/api/booking/waitlist/?$", "booking", "booking_setup"),
    _rule("PATCH DELETE", r"^/api/booking/waitlist/[0-9a-fA-F-]{36}/?$", "booking", "booking_setup"),
    _rule("POST", r"^/api/booking/waitlist/[0-9a-fA-F-]{36}/offer/?$", "booking", "booking_setup"),
    # — услуги салона (над каталогом): смотреть — журнал и каталог, менять — «Мастера и график» и каталог —
    _rule("GET", r"^/api/booking/services/?$", "booking", "booking_setup", "catalog"),
    _rule("POST", r"^/api/booking/services(/categories/(rename|order))?/?$", "booking_setup", "catalog"),
    _rule("PATCH DELETE", r"^/api/booking/services/[^/]+/?$", "booking_setup", "catalog"),
    # — кабинет мастера: только своё (какой мастер — по привязке входа, api/booking.py → _me_resource) —
    _rule("GET", r"^/api/booking/me(/clients|/slots|/team)?/?$", "booking_own"),
    _rule("POST", r"^/api/booking/me/(bookings|media)/?$", "booking_own"),
    _rule("PATCH", r"^/api/booking/me/(bookings/[^/]+|profile)/?$", "booking_own"),
    _rule("DELETE", r"^/api/booking/me/media/[^/]+/?$", "booking_own"),
    # — фото мастеров (портфолио, сертификаты) — у кого «Мастера и график» —
    _rule("POST", r"^/api/booking/resources/[^/]+/media/?$", "booking_setup"),
    _rule("DELETE", r"^/api/booking/resources/[^/]+/media/[^/]+/?$", "booking_setup"),
    # — аналитика (расходы сотруднику не отдаются — api/analytics.py) —
    _rule("GET", r"^/api/analytics/(report|export\.csv)/?$", "analytics"),
    # — финансы: бухгалтер и управляющий —
    _rule("GET", r"^/api/finance/(summary|expenses)/?$", "finance"),
    _rule("POST", r"^/api/finance/expenses/?$", "finance"),
    _rule("PATCH DELETE", r"^/api/finance/expenses/[^/]+/?$", "finance"),
    _rule("PATCH", r"^/api/finance/payroll/[^/]+/?$", "finance"),
    # — касса (шаг 3.1): оплату и свою смену ведёт администратор («Онлайн-запись»); все смены — бухгалтер
    #   («Финансы»; закрыть чужую смену и увидеть все — проверяет services/cashbox.can_manage)
    _rule("GET", r"^/api/cash/(state|shifts|receipts)/?$", "booking", "finance"),
    _rule("GET", r"^/api/cash/shifts/[0-9a-fA-F-]{36}/?$", "booking", "finance"),
    _rule("POST", r"^/api/cash/shifts/[0-9a-fA-F-]{36}/close/?$", "booking", "finance"),
    _rule("GET", r"^/api/cash/booking/[0-9a-fA-F-]{36}/?$", "booking"),
    _rule("POST", r"^/api/cash/(pay|moves|shifts/open)/?$", "booking"),
    _rule("POST", r"^/api/cash/receipts/[0-9a-fA-F-]{36}/refund/?$", "booking"),
    # шаг 3.2: долги — видят администратор и бухгалтер, напоминает администратор; списать и отчёт дня — только владелец
    _rule("GET", r"^/api/cash/debts/?$", "booking", "finance"),
    _rule("POST", r"^/api/cash/debts/[0-9a-fA-F-]{36}/remind/?$", "booking"),
    # шаг 3.3: ведомость, авансы/штрафы/премии, выплаты, схема — бухгалтер (finance); выход мастера — ещё и администратор
    _rule("GET", r"^/api/payroll/(sheet|masters/[0-9a-fA-F-]{36})/?$", "finance"),
    _rule("PUT", r"^/api/payroll/masters/[0-9a-fA-F-]{36}/scheme/?$", "finance"),
    _rule("POST", r"^/api/payroll/(adjustments|payouts)/?$", "finance"),
    _rule("DELETE", r"^/api/payroll/adjustments/[0-9a-fA-F-]{36}/?$", "finance"),
    _rule("GET", r"^/api/payroll/attendance/?$", "booking", "finance"),
    _rule("PUT", r"^/api/payroll/attendance/?$", "booking", "finance"),
    # — журнал действий (Voksy Beauty 1.7): управляющий; история записи в её карточке — тому же разделу —
    _rule("GET", r"^/api/beauty/activity/?$", "activity"),
    # клиенты салона (шаг 2.1): список и карточка — раздел «Клиенты»; выгрузка — только владелец (правила нет)
    _rule("GET", r"^/api/beauty/clients/?$", "crm"),
    _rule("GET", r"^/api/beauty/clients/[0-9a-fA-F-]{36}/?$", "crm", "inbox", "booking"),
    # автоматизации и журнал отправок (шаг 2.2) — «Мастера и график» (управляющий, администратор)
    _rule("GET", r"^/api/beauty/automations(/queue)?/?$", "booking_setup"),
    _rule("PUT", r"^/api/beauty/automations/[a-z0-9_]+/?$", "booking_setup"),
    _rule("POST", r"^/api/beauty/automations/[a-z0-9_]+/preview/?$", "booking_setup"),
    _rule("POST", r"^/api/beauty/automations/queue/[0-9a-fA-F-]{36}/(retry|cancel)/?$", "booking_setup"),
    # — отзывы салона (шаг 2.3): проверить 1–3, ответить, скрыть —
    _rule("GET", r"^/api/beauty/reviews/?$", "booking_setup"),
    _rule("PUT", r"^/api/beauty/reviews/settings/?$", "booking_setup"),
    _rule("POST", r"^/api/beauty/reviews/[0-9a-fA-F-]{36}/(publish|hide|reply)/?$", "booking_setup"),
]


def staff_allowed(perms: Iterable[str], method: str, path: str) -> bool:
    """Разрешён ли сотруднику с разделами perms запрос method path. Нет правила — нельзя."""
    have = frozenset(perms or ())
    m = (method or "GET").upper()
    if m in ("HEAD", "OPTIONS"):
        m = "GET"
    for methods, rx, need in STAFF_RULES:
        if m in methods and rx.match(path or ""):
            if not need or (have & need):
                return True
    return False


def clean_permissions(perms) -> List[str]:
    """Только известные разделы, в порядке PERMISSIONS, без повторов."""
    got = {str(p).strip() for p in (perms or []) if p}
    return [k for k in PERM_KEYS if k in got]


MASTER_ONLY_MESSAGE = ("Роль «Мастер» — только свой журнал: мастер видит свои записи и меняет только свой профиль. "
                       "Уберите другие разделы или снимите «Свой журнал (мастер)».")


def check_master_only(perms) -> None:
    """«Свой журнал (мастер)» не совмещается ни с чем: с журналом салона, настройками или кассой массажист
    видел чужие записи и правил «Страницу салона» (Тай Сабай, 01.12.2026)."""
    perms = clean_permissions(perms)
    if MASTER_PERM in perms and len(perms) > 1:
        raise TeamError("master_only", MASTER_ONLY_MESSAGE)


def is_master_only(perms) -> bool:
    return clean_permissions(perms) == [MASTER_PERM]


def fix_mixed_master_permissions(engine) -> int:
    """Старые сотрудники с «Свой журнал» + другими разделами: привязан к мастеру журнала — остаётся только
    «Свой журнал»; не привязан — «Свой журнал» снимается (без мастера он пустой). Атомарно (FOR UPDATE
    в CTE: воркеры не задвоят), в журнал действий — по строке на сотрудника. Возвращает, скольких поправили."""
    from sqlalchemy import text as _t
    from backend.db.session import SessionLocal
    db = SessionLocal()
    fixed = 0
    try:
        rows = db.execute(_t("""
            WITH old AS (
                SELECT tm.id, tm.permissions,
                       EXISTS (SELECT 1 FROM booking_resources br WHERE br.team_member_id = tm.id) AS linked
                FROM team_members tm
                WHERE tm.permissions ? 'booking_own' AND jsonb_array_length(tm.permissions) > 1
                FOR UPDATE OF tm)
            UPDATE team_members t SET permissions = CASE WHEN old.linked THEN '["booking_own"]'::jsonb
                                                       ELSE t.permissions - 'booking_own' END
            FROM old WHERE t.id = old.id
            RETURNING t.id, t.owner_id, t.name, old.permissions, old.linked
        """)).fetchall()
        from backend.services import activity
        for mid, owner_id, name, old, linked in rows:
            fixed += 1
            was = _perm_titles(clean_permissions(old))
            activity.log(db, owner_id, "team.update", "team",
                         f"{name}: разделы приведены к роли " + ("«Мастер» — только свой журнал" if linked
                                                                 else "без «Свой журнал» (не привязан к мастеру)")
                         + f" (было: {was})", object_id=mid, actor=activity._actor("system"))
        db.commit()
        for r in rows:
            invalidate(r[0])
        if fixed:
            logger.warning(f"[TEAM] {fixed} сотрудник(ов): «Свой журнал» больше не совмещается с другими разделами")
    except Exception as e:
        db.rollback()
        logger.error(f"[TEAM] fix mixed master permissions: {e}")
    finally:
        db.close()
    return fixed


def sections(perms: Iterable[str], catalog_title: Optional[str] = None) -> List[Dict[str, str]]:
    """Разделы кабинета сотрудника по порядку: меню, вкладки телефона, первая страница после входа."""
    have = set(perms or ())
    out = []
    for key, href, icon, label, ky in SECTION_PAGES:
        if key == "booking":
            ok = bool(have & set(BOOKING_PERMS))
        elif key == "cash":            # касса (шаг 3.1): администратор принимает оплату, бухгалтер смотрит смены
            ok = bool(have & {"booking", "finance"})
        elif key == "payroll":         # зарплата (шаг 3.3): ведомость и выплаты — бухгалтер
            ok = "finance" in have
        else:
            ok = key in have
        if not ok:
            continue
        if key == "catalog" and catalog_title:
            label = ky = catalog_title
        out.append({"id": key, "href": href, "icon": icon, "label": label, "ky": ky})
    return out


def home_page(perms: Iterable[str]) -> str:
    s = sections(perms)
    return s[0]["href"] if s else "/static/inbox.html"


# ───────────────────────────── снимок сотрудника (кэш) ─────────────────────────────

_CACHE: Dict[str, Tuple[float, Optional[Dict[str, Any]]]] = {}
_CACHE_LOCK = threading.Lock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def invalidate(member_id=None) -> None:
    with _CACHE_LOCK:
        if member_id is None:
            _CACHE.clear()
        else:
            _CACHE.pop(str(member_id), None)


def _load_snapshot(member_id: str) -> Optional[Dict[str, Any]]:
    from backend.db.session import SessionLocal
    from backend.models.team import TeamMember
    from backend.models.user import User
    try:
        mid = uuid.UUID(str(member_id))
    except (ValueError, TypeError):
        return None
    db = SessionLocal()
    try:
        m = db.query(TeamMember).filter(TeamMember.id == mid).first()
        if m is None:
            return None
        owner_active = db.query(User.is_active).filter(User.id == m.owner_id).scalar()
        snap = {
            "id": str(m.id), "owner_id": str(m.owner_id), "name": m.name, "email": m.email,
            "role_title": m.role_title, "active": bool(m.is_active), "reason": m.status_reason,
            "version": int(m.token_version or 1), "permissions": clean_permissions(m.permissions),
            "owner_active": bool(owner_active),
        }
        now = _now()
        seen = _aware(m.last_seen_at)
        if m.is_active and (seen is None or now - seen > SEEN_EVERY):
            m.last_seen_at = now
            db.commit()
        return snap
    except Exception as e:
        db.rollback()
        logger.warning(f"[TEAM] snapshot {member_id}: {e}")
        raise
    finally:
        db.close()


def snapshot(member_id) -> Optional[Dict[str, Any]]:
    """Снимок сотрудника из кэша воркера (SNAPSHOT_TTL) или из базы."""
    key = str(member_id)
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > now:
            return hit[1]
    snap = _load_snapshot(key)
    with _CACHE_LOCK:
        _CACHE[key] = (now + SNAPSHOT_TTL, snap)
        if len(_CACHE) > 5000:
            _CACHE.clear()
    return snap


async def snapshot_async(member_id) -> Optional[Dict[str, Any]]:
    key = str(member_id)
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
    return await asyncio.to_thread(snapshot, key)


def session_error(snap: Optional[Dict[str, Any]], owner_id: str, version: int) -> Optional[str]:
    """Почему токен сотрудника больше не действует (None — действует)."""
    if snap is None or str(snap.get("owner_id")) != str(owner_id):
        return "staff_not_found"
    if not snap.get("owner_active"):
        return "owner_inactive"
    if not snap.get("active"):
        return "staff_disabled"
    if int(version or 0) != int(snap.get("version") or 0):
        return "staff_session_expired"
    return None


SESSION_MESSAGES = {
    "staff_not_found": "Учётная запись сотрудника удалена. Обратитесь к владельцу кабинета.",
    "owner_inactive": "Кабинет владельца отключён.",
    "staff_disabled": "Владелец выключил вам доступ.",
    "staff_session_expired": "Пароль изменён — войдите заново.",
}


def staff_of(user) -> Optional[str]:
    """id сотрудника, если запрос сделан сотрудником (иначе None)."""
    return getattr(user, "_staff_member_id", None)


# ───────────────────────────── вход ─────────────────────────────

DISABLED_MESSAGES = {
    "owner": "Владелец кабинета выключил вам доступ. Обратитесь к нему.",
    "unpaid": "Доступ приостановлен: место сотрудника не оплачено. Попросите владельца пополнить кошелёк.",
    "plan": "Доступ приостановлен: у владельца закончился тариф.",
}


def normalize_email(email) -> str:
    return str(email or "").strip().lower()


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")


def _email_login_ok(email: str) -> bool:
    """Тот же разбор email, что у формы входа (EmailStr): иначе сотрудника можно было бы завести,
    а войти он не смог бы (например, домены .test / .local форма входа не принимает)."""
    try:
        from pydantic import EmailStr, TypeAdapter
        TypeAdapter(EmailStr).validate_python(email)
        return True
    except Exception:
        return False


def find_member_by_email(db: Session, email):
    from backend.models.team import TeamMember
    key = normalize_email(email)
    if not key:
        return None
    return db.query(TeamMember).filter(TeamMember.email == key).first()


def authenticate(db: Session, email: str, password: str) -> Tuple[Optional[Any], Optional[str]]:
    """
    Вход сотрудника. (сотрудник, None) — пустили; (None, код) — нет:
    invalid (нет такого или неверный пароль), owner_inactive, disabled:<причина>.
    """
    from backend.core.security import hash_password, needs_rehash, verify_password
    from backend.models.user import User
    m = find_member_by_email(db, email)
    if m is None or not verify_password(password or "", m.password_hash):
        return None, "invalid"
    owner = db.query(User).filter(User.id == m.owner_id).first()
    if owner is None or not owner.is_active:
        return None, "owner_inactive"
    if not m.is_active:
        return None, "disabled:" + (m.status_reason or "owner")
    try:
        if needs_rehash(m.password_hash):
            m.password_hash = hash_password(password)
    except Exception as e:
        logger.warning(f"[TEAM] rehash skipped: {e}")
    m.last_login_at = m.last_seen_at = _now()
    db.commit()
    return m, None


def owner_label(owner) -> str:
    name = " ".join(x for x in [getattr(owner, "first_name", None), getattr(owner, "last_name", None)] if x).strip()
    return name or getattr(owner, "company_name", None) or (getattr(owner, "email", "") or "").split("@")[0]


def staff_profile(db: Session, owner, member_id) -> Optional[Dict[str, Any]]:
    """Кто работает (для /api/users/me и ответа на вход): имя, разделы, меню, домашняя страница."""
    from backend.models.team import TeamMember
    try:
        m = db.query(TeamMember).filter(TeamMember.id == uuid.UUID(str(member_id))).first()
    except (ValueError, TypeError):
        return None
    if m is None:
        return None
    perms = clean_permissions(m.permissions)
    catalog_title = None
    try:
        from backend.services import business_profile
        catalog_title = (business_profile.resolve(owner).get("catalog") or {}).get("title")
    except Exception:
        catalog_title = None
    menu = sections(perms, catalog_title)
    return {
        "id": str(m.id), "name": m.name, "email": m.email, "role_title": m.role_title,
        "permissions": perms, "menu": menu, "home": menu[0]["href"] if menu else "/static/inbox.html",
        "owner_name": owner_label(owner), "company": getattr(owner, "company_name", None),
    }


# ───────────────────────────── места: оплата ─────────────────────────────

def seat_price_tyiyn() -> int:
    return max(0, int(TEAM_SEAT_SOM)) * 100


def owner_is_free(owner) -> bool:
    from backend.services.wallet_service import is_free_user
    return is_free_user(owner)


def owner_plan_ok(owner) -> bool:
    """Сотрудники — на тарифах с ботом (Старт, Profi, Voksy Beauty, пробный)."""
    try:
        return owner.agent_mode() in ("full", "reactive")
    except Exception:
        return False


def included_terms(db: Session, owner) -> Optional[Dict[str, Any]]:
    """Места входят в тариф (Voksy Beauty): {limit, until, plan_name, trial}. None — прежние правила
    (место за TEAM_SEAT_SOM с кошелька)."""
    try:
        from backend.services.plan_catalog import staff_terms
        return staff_terms(db, owner)
    except Exception as e:
        logger.warning(f"[TEAM] staff terms of {getattr(owner, 'id', '?')}: {e}")
        return None


def _total_cap(terms: Optional[Dict[str, Any]]) -> int:
    """Сколько сотрудников (вместе с выключенными) можно держать в списке."""
    if terms is None:
        return TEAM_MAX_MEMBERS
    limit = terms.get("limit")
    return (int(limit) + 20) if limit else 200


def _active_others(db: Session, owner_id, member, older_only: bool = False) -> int:
    """Сколько ещё сотрудников владельца включено (older_only — только добавленных раньше этого)."""
    from backend.models.team import TeamMember
    q = db.query(TeamMember.id).filter(TeamMember.owner_id == owner_id, TeamMember.is_active.is_(True),
                                       TeamMember.id != member.id)
    if older_only and member.created_at is not None:
        q = q.filter(TeamMember.created_at < member.created_at)
    return q.count()


class TeamError(Exception):
    def __init__(self, code: str, message: str, status: int = 400, extra: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code, self.message, self.status, self.extra = code, message, status, extra or {}


def _som(tyiyn: int) -> str:
    v = round((tyiyn or 0) / 100, 2)
    return (f"{v:,.0f}" if v == int(v) else f"{v:,.2f}").replace(",", " ")


def pay_seat(db: Session, owner_id, member, *, now: Optional[datetime] = None, renewal: bool = False) -> str:
    """
    Оплатить (продлить) место сотрудника. Строка владельца — под блокировкой (как у кошелька), поэтому
    два одновременных добавления не обойдут ни баланс, ни лимит тарифа. Коммитит сам.

      "ok"         — место продлено (paid_until);
      "no_money"   — на кошельке меньше TEAM_SEAT_SOM (прежние тарифы);
      "over_limit" — Beauty: включённых сотрудников уже столько, сколько даёт тариф (при продлении —
                     считаются только добавленные раньше: остаются первые по дате добавления);
      "plan_ended" — Beauty: срок тарифа уже прошёл (или владелец не найден).
    При отказе ничего не меняется (транзакция откатана). Админу места бесплатны и без срока.
    """
    from backend.models.wallet_transaction import WalletTransactionType
    from backend.services.wallet_service import WalletService
    now = now or _now()
    owner = WalletService._lock_user(db, owner_id)
    if owner is None:
        db.rollback()
        return "plan_ended"
    base = _aware(member.paid_until)
    base = base if base and base > now else now
    if owner_is_free(owner):
        member.paid_until = None   # без срока: продлевать нечего
        db.commit()
        return "ok"
    terms = included_terms(db, owner)
    if terms is not None:
        until = _aware(terms.get("until"))
        if until is None or until <= now:
            db.rollback()
            return "plan_ended"
        limit = terms.get("limit")
        if limit and _active_others(db, owner.id, member, older_only=renewal) >= int(limit):
            db.rollback()
            return "over_limit"
        member.paid_until = until    # место живёт, пока живёт тариф; продление — вместе с тарифом
        db.commit()
        logger.info(f"[TEAM] seat {member.id} included in {terms.get('plan_name')} → owner {owner.id}, until {until}")
        return "ok"
    price = seat_price_tyiyn()
    if int(owner.wallet_balance or 0) < price:
        db.rollback()
        return "no_money"
    WalletService._add(db, owner, WalletTransactionType.TEAM, -price,
                       note=f"Сотрудник «{member.name}» — {TEAM_SEAT_DAYS} дней")
    member.paid_until = base + timedelta(days=TEAM_SEAT_DAYS)
    db.commit()
    logger.info(f"[TEAM] seat {member.id} paid {price / 100:.0f} KGS → owner {owner.id}, until {member.paid_until}")
    return "ok"


def charge_seat(db: Session, owner_id, member, *, now: Optional[datetime] = None) -> bool:
    """Совместимость: True — место оплачено/продлено (см. pay_seat)."""
    return pay_seat(db, owner_id, member, now=now) == "ok"


def _limit_error(terms: Dict[str, Any]) -> TeamError:
    from backend.services.plan_catalog import limit_message
    return TeamError("plan_limit", limit_message(terms), 402,
                     {"limit": terms.get("limit"), "plan": terms.get("plan_name")})


def _seat_error(result: str, owner, terms: Optional[Dict[str, Any]]) -> TeamError:
    if result == "over_limit" and terms:
        return _limit_error(terms)
    if result == "plan_ended":
        return TeamError("plan_required", "Тариф закончился — продлите его, чтобы включить сотрудников", 402)
    return _need_money_error(owner)


def _need_money_error(owner, count: int = 1) -> TeamError:
    need = seat_price_tyiyn() * count
    have = int(getattr(owner, "wallet_balance", 0) or 0)
    return TeamError(
        "wallet_low",
        f"Место сотрудника стоит {TEAM_SEAT_SOM} сом в месяц. На кошельке {_som(have)} сом — пополните кошелёк.",
        402, {"need_som": need / 100, "balance_som": have / 100},
    )


# ───────────────────────────── владелец: список и правка ─────────────────────────────

def _seen_text(dt: Optional[datetime], now: datetime) -> Optional[str]:
    dt = _aware(dt)
    if dt is None:
        return None
    return dt.isoformat()


def member_dict(m, now: Optional[datetime] = None) -> Dict[str, Any]:
    now = now or _now()
    paid = _aware(m.paid_until)
    seen = _aware(m.last_seen_at)
    return {
        "id": str(m.id), "email": m.email, "name": m.name, "phone": m.phone, "role_title": m.role_title,
        "permissions": clean_permissions(m.permissions), "is_active": bool(m.is_active),
        "status_reason": m.status_reason,
        "paid_until": paid.isoformat() if paid else None,
        "days_left": max(0, int((paid - now).total_seconds() // 86400)) if paid else None,
        "last_login_at": _seen_text(m.last_login_at, now), "last_seen_at": seen.isoformat() if seen else None,
        "online": bool(m.is_active and seen and now - seen < timedelta(minutes=10)),
        "created_at": _aware(m.created_at).isoformat() if m.created_at else None,
        "role_id": str(m.role_id) if getattr(m, "role_id", None) else None,
    }


def available_permissions(owner) -> List[Dict[str, Any]]:
    """Разделы для галочек владельца: запись — только если модуль записи включён."""
    booking_on = orders_on = False
    try:
        from backend.services import business_profile
        mods = business_profile.modules_of(owner)
        booking_on = bool(mods.get("booking")) and business_profile.page_ready("booking.html")
        orders_on = bool(mods.get("orders")) and business_profile.page_ready("orders.html")
        catalog_title = (business_profile.resolve(owner).get("catalog") or {}).get("title")
    except Exception:
        catalog_title = None
    out = []
    for p in PERMISSIONS:
        item = dict(p)
        if p["key"] == "catalog" and catalog_title:
            item["title"] = catalog_title
        if p["key"] in BOOKING_MODULE_PERMS:
            item["available"] = booking_on
        elif p["key"] == "orders":
            item["available"] = orders_on
        elif p["key"] == "finance":
            item["available"] = booking_on or orders_on      # страница «Финансы» — у записи и заказов
        else:
            item["available"] = True
        out.append(item)
    return out


def list_members(db: Session, owner_id) -> List[Any]:
    from backend.models.team import TeamMember
    return (db.query(TeamMember).filter(TeamMember.owner_id == owner_id)
            .order_by(TeamMember.created_at.asc()).all())


# ───────────────────────────── мастер журнала ↔ вход сотрудника ─────────────────────────────
# Один вход — один мастер (booking_resources.team_member_id). Владелец видит связку на «Сотрудниках»
# и выбирает мастера прямо там (раньше — только в карточке мастера, и «Мастер 2» на «Сотрудниках»
# не сходился с «Нурсултаном» в журнале).

GENERIC_NAME_RE = re.compile(r"^\s*(мастер|master|сотрудник|массажист|massage)\s*[-№#]?\s*\d*\s*$", re.I)


def is_generic_name(name: Optional[str]) -> bool:
    return bool(GENERIC_NAME_RE.match(name or ""))


def masters_of(db: Session, owner_id) -> List[Dict[str, Any]]:
    """Мастера журнала владельца (для выбора на «Сотрудниках»): id, имя, к какому входу привязан."""
    try:
        from backend.models.booking import BookingResource
        rows = (db.query(BookingResource).filter(BookingResource.user_id == owner_id)
                .order_by(BookingResource.is_active.desc(), BookingResource.created_at).all())
    except Exception as e:
        db.rollback()
        logger.warning(f"[TEAM] masters of {owner_id}: {e}")
        return []
    out = []
    for r in rows:
        out.append({"id": str(r.id), "name": r.name, "is_active": bool(r.is_active),
                    "color": getattr(r, "color", None),
                    "team_member_id": str(r.team_member_id) if getattr(r, "team_member_id", None) else None})
    return out


def link_master(db: Session, owner, member, master_id) -> Optional[Any]:
    """Привязать вход сотрудника к мастеру журнала (master_id пусто — отвязать). Без commit.
    Имя сотрудника «Мастер 2» (служебное) заменяется именем мастера. Вернёт мастера или None."""
    from backend.models.booking import BookingResource
    q = db.query(BookingResource).filter(BookingResource.user_id == owner.id)
    current = q.filter(BookingResource.team_member_id == member.id).all()
    if not master_id:
        for r in current:
            r.team_member_id = None
            _log_master(db, owner, r, f"{r.name}: вход {member.name} ({member.email}) отвязан")
        return None
    try:
        rid = uuid.UUID(str(master_id))
    except (ValueError, TypeError):
        raise TeamError("master_not_found", "Мастер не найден — обновите страницу", 404)
    r = q.filter(BookingResource.id == rid).first()
    if r is None:
        raise TeamError("master_not_found", "Мастер не найден — обновите страницу", 404)
    if r.team_member_id == member.id and len(current) == 1:
        return r
    for x in current:
        if x.id != r.id:
            x.team_member_id = None
    r.team_member_id = member.id
    if is_generic_name(member.name) and r.name and not is_generic_name(r.name):
        member.name = r.name[:120]
    _log_master(db, owner, r, f"{r.name}: вход привязан к сотруднику {member.name} ({member.email})")
    return r


def _log_master(db: Session, owner, r, summary: str) -> None:
    from backend.services import activity
    activity.log(db, owner.id, "master.login", "master", summary, object_id=r.id, user=owner)


def _master_exists(db: Session, owner_id, master_id) -> None:
    from backend.models.booking import BookingResource
    try:
        rid = uuid.UUID(str(master_id))
    except (ValueError, TypeError):
        raise TeamError("master_not_found", "Мастер не найден — обновите страницу", 404)
    if db.query(BookingResource.id).filter(BookingResource.user_id == owner_id, BookingResource.id == rid).first() is None:
        raise TeamError("master_not_found", "Мастер не найден — обновите страницу", 404)


def sync_master_name(db: Session, owner_id, resource, old_name: Optional[str]) -> None:
    """Мастера переименовали — привязанный вход с тем же (или служебным) именем получает новое. Без commit."""
    mid = getattr(resource, "team_member_id", None)
    new = (getattr(resource, "name", None) or "").strip()
    if not mid or not new or new == (old_name or "").strip():
        return
    from backend.models.team import TeamMember
    m = db.query(TeamMember).filter(TeamMember.id == mid, TeamMember.owner_id == owner_id).first()
    if m is None:
        return
    if (m.name or "").strip() == (old_name or "").strip() or is_generic_name(m.name):
        m.name = new[:120]
        invalidate(m.id)


# ───────────────────────────── свои роли владельца ─────────────────────────────

ROLE_LIMIT = 30


def list_roles(db: Session, owner_id) -> List[Any]:
    from backend.models.team import TeamRole
    try:
        return db.query(TeamRole).filter(TeamRole.owner_id == owner_id).order_by(TeamRole.created_at).all()
    except Exception as e:
        db.rollback()
        logger.warning(f"[TEAM] roles of {owner_id}: {e}")
        return []


def get_role(db: Session, owner_id, role_id, missing_ok: bool = False):
    from backend.models.team import TeamRole
    try:
        rid = uuid.UUID(str(role_id))
    except (ValueError, TypeError):
        if missing_ok:
            return None
        raise TeamError("role_not_found", "Роль не найдена — обновите страницу", 404)
    r = db.query(TeamRole).filter(TeamRole.id == rid, TeamRole.owner_id == owner_id).first()
    if r is None and not missing_ok:
        raise TeamError("role_not_found", "Роль не найдена — обновите страницу", 404)
    return r


def role_dict(r, counts: Optional[Dict[str, int]] = None) -> Dict[str, Any]:
    return {"id": str(r.id), "title": r.title, "permissions": clean_permissions(r.permissions),
            "members": (counts or {}).get(str(r.id), 0)}


def _role_title(title) -> str:
    t = re.sub(r"\s+", " ", (title or "").strip())[:80]
    if not t:
        raise TeamError("role_title", "Назовите роль: например, «Массажист» или «Старший администратор»")
    return t


def save_role(db: Session, owner, *, title, permissions, role_id=None) -> Any:
    """Создать или изменить свою роль. Изменение разделов роли сразу меняет их у всех сотрудников с ней."""
    from backend.models.team import TeamMember, TeamRole
    perms = clean_permissions(permissions)
    if not perms:
        raise TeamError("no_permissions", "Отметьте хотя бы один раздел для роли")
    check_master_only(perms)
    t = _role_title(title)
    same = [r for r in list_roles(db, owner.id) if r.title.lower() == t.lower() and str(r.id) != str(role_id or "")]
    if same:
        raise TeamError("role_exists", f"Роль «{t}» уже есть — выберите другое название")
    if role_id:
        r = get_role(db, owner.id, role_id)
        before = (r.title, _perm_titles(r.permissions))
        r.title, r.permissions = t, perms
        members = db.query(TeamMember).filter(TeamMember.owner_id == owner.id, TeamMember.role_id == r.id).all()
        for m in members:
            m.permissions = perms
            m.role_title = t
            invalidate(m.id)
        _log(db, owner, "team.role", f"Роль «{t}»: " + (f"было «{before[0]}», " if before[0] != t else "")
             + f"разделы: {_perm_titles(perms)}" + (f" · у {len(members)} сотр." if members else ""), r.id)
    else:
        if len(list_roles(db, owner.id)) >= ROLE_LIMIT:
            raise TeamError("role_limit", f"Ролей можно сделать до {ROLE_LIMIT}")
        r = TeamRole(owner_id=owner.id, title=t, permissions=perms)
        db.add(r)
        db.flush()
        _log(db, owner, "team.role", f"Новая роль «{t}»: {_perm_titles(perms)}", r.id)
    db.commit()
    db.refresh(r)
    return r


def delete_role(db: Session, owner, role_id) -> None:
    """Удалить роль. Сотрудники с ней остаются со своими разделами, просто «без роли»."""
    from backend.models.team import TeamMember
    r = get_role(db, owner.id, role_id)
    db.query(TeamMember).filter(TeamMember.owner_id == owner.id, TeamMember.role_id == r.id).update(
        {"role_id": None}, synchronize_session=False)
    _log(db, owner, "team.role", f"Роль «{r.title}» удалена", r.id)
    db.delete(r)
    db.commit()


def seats_cost_money(db: Session, owner) -> bool:
    """Списывает ли добавление сотрудника деньги с кошелька (старые тарифы). У Voksy Beauty места в тарифе,
    у админа — бесплатно: тогда поддержка может заводить сотрудников и при входе в кабинет клиента."""
    if owner_is_free(owner):
        return False
    return included_terms(db, owner) is None


def team_summary(db: Session, owner, viewer=None) -> Dict[str, Any]:
    """viewer — id сотрудника-управляющего (раздел «Сотрудники»): видит только мастеров, без ролей и денег."""
    now = _now()
    members = list_members(db, owner.id)
    if viewer:
        members = [m for m in members if is_master_only(m.permissions) and str(m.id) != str(viewer)]
    active = [m for m in members if m.is_active]
    free = owner_is_free(owner)
    terms = None if free else included_terms(db, owner)
    booking_on = any(p.get("key") == "booking_own" and p.get("available") for p in available_permissions(owner))
    masters = masters_of(db, owner.id) if booking_on else []
    by_member = {x["team_member_id"]: x for x in masters if x["team_member_id"]}
    member_rows = []
    for m in members:
        d = member_dict(m, now)
        x = by_member.get(str(m.id))
        d["master"] = {"id": x["id"], "name": x["name"], "is_active": x["is_active"]} if x else None
        member_rows.append(d)
    roles = list_roles(db, owner.id) if not viewer else []
    role_counts: Dict[str, int] = {}
    for m in members:
        if getattr(m, "role_id", None):
            role_counts[str(m.role_id)] = role_counts.get(str(m.role_id), 0) + 1
    out = {
        "members": member_rows, "masters": masters, "booking_on": booking_on,
        "roles": [role_dict(r, role_counts) for r in roles], "limited": bool(viewer),
        "seat_som": TEAM_SEAT_SOM, "seat_days": TEAM_SEAT_DAYS, "max_members": TEAM_MAX_MEMBERS,
        "active_count": len(active), "monthly_som": 0 if free else TEAM_SEAT_SOM * len(active),
        "can_add": len(members) < TEAM_MAX_MEMBERS, "free": free, "plan_ok": owner_plan_ok(owner) or free,
        "wallet_som": round(int(owner.wallet_balance or 0) / 100, 2),
        "permissions": available_permissions(owner),
        "included": False,
    }
    if terms is not None:
        # Voksy Beauty: места входят в тариф — без оплаты, но не больше лимита тарифа
        limit = terms.get("limit")
        until = _aware(terms.get("until"))
        out.update({
            "included": True, "seat_som": 0, "monthly_som": 0, "limit": limit,
            "plan_name": terms.get("plan_name"), "trial": bool(terms.get("trial")),
            "plan_until": until.isoformat() if until else None,
            "max_members": limit or _total_cap(terms),
            "can_add": (not limit or len(active) < int(limit)) and len(members) < _total_cap(terms),
        })
    return out


def generate_password() -> str:
    """Пароль, который легко продиктовать: 4 буквы, дефис, 4 цифры (без похожих l/1, o/0)."""
    letters = "abcdefghjkmnpqrstuvwxyz"
    digits = "23456789"
    return "".join(secrets.choice(letters) for _ in range(4)) + "-" + "".join(secrets.choice(digits) for _ in range(4))


def _check_password(pw: Optional[str]) -> str:
    pw = (pw or "").strip()
    if len(pw) < MIN_PASSWORD:
        raise TeamError("weak_password", f"Пароль — не короче {MIN_PASSWORD} символов")
    if len(pw) > 128:
        raise TeamError("weak_password", "Слишком длинный пароль")
    return pw


def _check_email(db: Session, email: str, exclude_id=None) -> str:
    from backend.models.user import find_user_by_email
    key = normalize_email(email)
    if not EMAIL_RE.match(key) or len(key) > 255 or not _email_login_ok(key):
        raise TeamError("invalid_email", "Проверьте email сотрудника")
    if find_user_by_email(db, key) is not None:
        raise TeamError("email_taken", "Этот email уже зарегистрирован как отдельный кабинет. Укажите другой email.")
    other = find_member_by_email(db, key)
    if other is not None and str(other.id) != str(exclude_id or ""):
        raise TeamError("email_taken", "Этот email уже есть у сотрудника — укажите другой.")
    return key


def _clean_name(name: Optional[str]) -> str:
    v = re.sub(r"\s+", " ", (name or "").strip())
    if not v:
        raise TeamError("name_required", "Укажите имя сотрудника")
    return v[:120]


def _clean_phone(phone: Optional[str]) -> Optional[str]:
    if not phone or not str(phone).strip():
        return None
    try:
        from backend.utils.phone import normalize_phone_e164
        return normalize_phone_e164(phone) or str(phone).strip()[:32]
    except Exception:
        return str(phone).strip()[:32]


def _get_member(db: Session, owner_id, member_id, lock: bool = False):
    from backend.models.team import TeamMember
    try:
        mid = uuid.UUID(str(member_id))
    except (ValueError, TypeError):
        raise TeamError("not_found", "Сотрудник не найден", 404)
    q = db.query(TeamMember).filter(TeamMember.id == mid, TeamMember.owner_id == owner_id)
    if lock:
        q = q.with_for_update()
    m = q.first()
    if m is None:
        raise TeamError("not_found", "Сотрудник не найден", 404)
    return m


def _perm_titles(perms) -> str:
    t = {p["key"]: p["title"] for p in PERMISSIONS}
    return ", ".join(t.get(k, k) for k in (perms or [])) or "—"


def _log(db: Session, owner, action: str, summary: str, member_id=None, changes=None) -> None:
    """Журнал действий кабинета (services/activity.py): сотрудники и права."""
    from backend.services import activity
    activity.log(db, owner.id, action, "team", summary, object_id=member_id, changes=changes, user=owner)


def create_member(db: Session, owner, *, name: str, email: str, password: Optional[str] = None,
                  phone: Optional[str] = None, role_title: Optional[str] = None,
                  permissions=None, master_id=None, role_id=None) -> Tuple[Any, str]:
    """Добавить сотрудника и оплатить место. Возвращает (сотрудник, пароль — показать один раз).
    role_id — своя роль владельца: разделы и должность берутся из неё."""
    from backend.core.security import hash_password
    from backend.models.team import TeamMember
    free = owner_is_free(owner)
    if not owner_plan_ok(owner) and not free:
        raise TeamError("plan_required", "Сотрудники доступны на тарифах Старт, Profi и Voksy Beauty", 402)
    role = get_role(db, owner.id, role_id) if role_id else None
    if role is not None:
        permissions = role.permissions
        role_title = role_title or role.title
    perms = clean_permissions(permissions)
    if not perms:
        raise TeamError("no_permissions", "Отметьте хотя бы один раздел, с которым будет работать сотрудник")
    check_master_only(perms)
    clean_name = _clean_name(name)
    key = _check_email(db, email)
    pw = _check_password(password) if password else generate_password()
    if master_id:
        _master_exists(db, owner.id, master_id)
    terms = None if free else included_terms(db, owner)
    members = list_members(db, owner.id)
    if terms is not None:
        limit = terms.get("limit")
        if limit and sum(1 for x in members if x.is_active) >= int(limit):
            raise _limit_error(terms)
        if len(members) >= _total_cap(terms):
            raise TeamError("limit", f"В списке уже {len(members)} сотрудников вместе с выключенными — удалите лишних")
    else:
        if len(members) >= TEAM_MAX_MEMBERS:
            raise TeamError("limit", f"Можно добавить до {TEAM_MAX_MEMBERS} сотрудников")
        if not free and int(owner.wallet_balance or 0) < seat_price_tyiyn():
            raise _need_money_error(owner)
    m = TeamMember(owner_id=owner.id, email=key, name=clean_name, phone=_clean_phone(phone),
                   role_title=(role_title or "").strip()[:80] or None, password_hash=hash_password(pw),
                   permissions=perms, is_active=True, token_version=1, role_id=role.id if role else None)
    db.add(m)
    db.flush()
    result = pay_seat(db, owner.id, m)   # при отказе rollback внутри — сотрудник не создан
    if result != "ok":
        db.rollback()
        raise _seat_error(result, owner, terms)
    db.refresh(m)
    _log(db, owner, "team.create", f"{m.name} ({m.email})" + (f" · {m.role_title}" if m.role_title else "")
         + f" · разделы: {_perm_titles(perms)}", m.id)
    if master_id:
        link_master(db, owner, m, master_id)     # мастер проверен до создания — ошибки здесь не будет
    db.commit()
    logger.info(f"[TEAM] owner {owner.id} added member {m.id} ({key}), perms={perms}")
    return m, pw


_KEEP = object()


def update_member(db: Session, owner, member_id, *, name=None, phone=None, role_title=None,
                  permissions=None, email=None, master_id=_KEEP, role_id=_KEEP):
    m = _get_member(db, owner.id, member_id)
    if role_id is not _KEEP:
        role = get_role(db, owner.id, role_id) if role_id else None
        m.role_id = role.id if role else None
        if role is not None:
            permissions = role.permissions
            role_title = role.title
    elif permissions is not None and m.role_id is not None:
        role = get_role(db, owner.id, m.role_id, missing_ok=True)
        if role is None or clean_permissions(role.permissions) != clean_permissions(permissions):
            m.role_id = None          # разделы поменяли руками — сотрудник больше не «по роли»
    before = {"name": m.name, "phone": m.phone, "role": m.role_title, "email": m.email,
              "permissions": _perm_titles(m.permissions)}
    if master_id is not _KEEP:
        link_master(db, owner, m, master_id)
        if name is not None and _clean_name(name) == before["name"]:
            name = None          # имя не меняли руками — оставляем то, что дала привязка («Мастер 2» → имя мастера)
    if name is not None:
        m.name = _clean_name(name)
    if phone is not None:
        m.phone = _clean_phone(phone)
    if role_title is not None:
        m.role_title = (role_title or "").strip()[:80] or None
    if email is not None and normalize_email(email) != m.email:
        m.email = _check_email(db, email, exclude_id=m.id)
        m.token_version = int(m.token_version or 1) + 1      # вход по старому email больше не действует
    if permissions is not None:
        perms = clean_permissions(permissions)
        if not perms:
            raise TeamError("no_permissions", "Отметьте хотя бы один раздел")
        check_master_only(perms)
        m.permissions = perms
    from backend.services import activity
    after = {"name": m.name, "phone": m.phone, "role": m.role_title, "email": m.email,
             "permissions": _perm_titles(m.permissions)}
    ch = activity.diff(before, after)
    if ch:
        labels = {"name": "имя", "phone": "телефон", "role": "должность", "email": "почта", "permissions": "разделы"}
        _log(db, owner, "team.update", f"{m.name}: " + "; ".join(f"{labels[k]}: {a or '—'} → {b or '—'}" for k, (a, b) in ch.items()),
             m.id, ch)
    db.commit()
    db.refresh(m)
    invalidate(m.id)
    return m


def set_password(db: Session, owner, member_id, password: Optional[str] = None) -> Tuple[Any, str]:
    """Новый пароль сотруднику (или сгенерировать). Старые входы сотрудника перестают действовать."""
    from backend.core.security import hash_password
    m = _get_member(db, owner.id, member_id)
    pw = _check_password(password) if password else generate_password()
    m.password_hash = hash_password(pw)
    m.token_version = int(m.token_version or 1) + 1
    _log(db, owner, "team.password", f"{m.name}: новый пароль, старые входы закрыты", m.id)
    db.commit()
    db.refresh(m)
    invalidate(m.id)
    return m, pw


def _host() -> str:
    try:
        from backend.core.config import settings
        return (getattr(settings, "HOST_URL", "") or "").rstrip("/") or "https://voksyai.online"
    except Exception:
        return "https://voksyai.online"


def access_email(owner, m, password: str) -> Tuple[str, str]:
    """(тема, HTML) письма сотруднику: где войти, email, пароль, приложение на телефон."""
    import html as _h
    from urllib.parse import quote
    host = _host()
    company = getattr(owner, "company_name", None) or owner_label(owner)
    login = f"{host}/static/login.html?email={quote(m.email)}"
    master = "booking_own" in clean_permissions(m.permissions)
    what = ("Там ваши записи на сегодня и вперёд, график команды и новые записи к вам."
            if master else "Там открыты разделы, которые выбрал владелец.")
    e = _h.escape
    subject = f"Ваш вход в кабинет {company} — Voksy AI"
    body = f"""<!DOCTYPE html><html lang="ru"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
<body style="margin:0;padding:0;background:#f5f7fb;font-family:Arial,sans-serif;color:#0f172a">
<div style="max-width:560px;margin:0 auto;padding:32px 18px">
<h1 style="color:#2a5ce8;font-size:24px;margin:0 0 18px">Voksy AI</h1>
<div style="background:#fff;border-radius:14px;padding:28px;border:1px solid #e5e9f2">
<h2 style="font-size:20px;margin:0 0 10px">Здравствуйте, {e(m.name)}!</h2>
<p style="font-size:15px;line-height:1.55;color:#334155;margin:0 0 18px">«{e(company)}» открыл вам вход в рабочий кабинет. {what}</p>
<table style="width:100%;border-collapse:collapse;font-size:15px;margin:0 0 20px">
<tr><td style="padding:10px 0;color:#64748b;width:90px">Email</td><td style="padding:10px 0;font-weight:bold">{e(m.email)}</td></tr>
<tr><td style="padding:10px 0;color:#64748b;border-top:1px solid #eef1f6">Пароль</td><td style="padding:10px 0;font-weight:bold;font-family:'Courier New',monospace;font-size:17px;letter-spacing:1px;border-top:1px solid #eef1f6">{e(password)}</td></tr>
</table>
<a href="{e(login)}" style="display:inline-block;background:#2a5ce8;color:#fff;text-decoration:none;font-weight:bold;padding:13px 22px;border-radius:10px;font-size:15px">Войти в кабинет</a>
<p style="font-size:14px;line-height:1.55;color:#64748b;margin:20px 0 0">На телефоне удобнее приложение: <a href="{e(host)}/app" style="color:#2a5ce8">{e(host.replace('https://', ''))}/app</a> — уведомления о новых записях придут прямо на телефон. Пароль можно сменить после входа: меню → «Сменить пароль».</p>
</div>
<p style="font-size:12px;color:#94a3b8;text-align:center;margin:18px 0 0">Письмо отправлено по просьбе владельца кабинета. Если вы не ждали его — просто удалите.</p>
</div></body></html>"""
    return subject, body


def send_access_email(db: Session, owner, member_id, password: str) -> Any:
    """Отправить сотруднику письмо с входом. Пароль проверяется по хэшу — отправить можно только настоящий
    (тот, что только что показали владельцу). Ошибка почты → TeamError с понятным текстом."""
    from backend.core.security import verify_password
    m = _get_member(db, owner.id, member_id)
    if not password or not verify_password(password, m.password_hash):
        raise TeamError("stale_password", "Этот пароль уже не действует — нажмите «Новый пароль» и отправьте его", 409)
    subject, body = access_email(owner, m, password)
    try:
        from backend.services.email_service import EmailService
        EmailService._send_email_smtp(m.email, subject, body)
    except Exception as e:
        logger.error(f"[TEAM] access email to {m.email} failed: {getattr(e, 'detail', e)}")
        raise TeamError("email_failed", "Письмо не ушло: почта платформы сейчас не отвечает. Отправьте доступ "
                                        "в WhatsApp или скопируйте и передайте сотруднику.", 502)
    _log(db, owner, "team.access_email", f"{m.name}: доступ отправлен на {m.email}", m.id)
    db.commit()
    logger.info(f"[TEAM] access email sent to member {m.id}")
    return m


def deactivate(db: Session, owner, member_id, reason: str = "owner"):
    m = _get_member(db, owner.id, member_id)
    m.is_active = False
    m.status_reason = reason
    m.token_version = int(m.token_version or 1) + 1
    _log(db, owner, "team.deactivate", f"{m.name}" + ({"owner": "", "unpaid": " · не хватило денег на место",
                                                         "plan": " · тариф закончился", "limit": " · лимит тарифа"}
                                                        .get(reason, "")), m.id)
    db.commit()
    db.refresh(m)
    invalidate(m.id)
    return m


def activate(db: Session, owner, member_id):
    """Включить сотрудника. Срок места прошёл — сначала оплатить новый."""
    now = _now()
    free = owner_is_free(owner)
    if not owner_plan_ok(owner) and not free:
        raise TeamError("plan_required", "Сотрудники доступны на тарифах Старт, Profi и Voksy Beauty", 402)
    terms = None if free else included_terms(db, owner)
    m = _get_member(db, owner.id, member_id, lock=True)
    if m.is_active:
        db.rollback()
        return m
    paid = _aware(m.paid_until)
    if terms is not None:
        # Beauty: место входит в тариф — проверяем лимит и ставим срок места = срок тарифа
        result = pay_seat(db, owner.id, m, now=now)
        if result != "ok":
            raise _seat_error(result, owner, terms)
        m = _get_member(db, owner.id, member_id, lock=True)
    elif not free and (paid is None or paid <= now):
        result = pay_seat(db, owner.id, m, now=now)
        if result != "ok":
            raise _seat_error(result, owner, terms)
        m = _get_member(db, owner.id, member_id, lock=True)
    m.is_active = True
    m.status_reason = None
    _log(db, owner, "team.activate", m.name, m.id)
    db.commit()
    db.refresh(m)
    invalidate(m.id)
    return m


def delete_member(db: Session, owner, member_id) -> None:
    from sqlalchemy import text as _text
    m = _get_member(db, owner.id, member_id)
    mid = m.id
    try:   # мастер журнала, привязанный к этому входу, остаётся без входа
        db.execute(_text("UPDATE booking_resources SET team_member_id = NULL WHERE user_id = :o AND team_member_id = :m"),
                   {"o": str(owner.id), "m": str(mid)})
    except Exception as e:
        db.rollback()
        logger.warning(f"[TEAM] unlink master of {mid}: {e}")
        m = _get_member(db, owner.id, member_id)
    _log(db, owner, "team.delete", f"{m.name} ({m.email})", mid)
    db.delete(m)
    db.commit()
    invalidate(mid)


def change_own_password(db: Session, member_id, old: str, new: str) -> None:
    """Сотрудник сам меняет пароль (старый обязателен). Другие его входы перестают действовать."""
    from backend.core.security import hash_password, verify_password
    from backend.models.team import TeamMember
    m = db.query(TeamMember).filter(TeamMember.id == uuid.UUID(str(member_id))).first()
    if m is None:
        raise TeamError("not_found", "Сотрудник не найден", 404)
    if not verify_password(old or "", m.password_hash):
        raise TeamError("wrong_password", "Текущий пароль неверный")
    m.password_hash = hash_password(_check_password(new))
    m.token_version = int(m.token_version or 1) + 1
    db.commit()
    invalidate(m.id)
    return m


# ───────────────────────────── инбокс: личные настройки сотрудника ─────────────────────────────

def member_prefs(db: Session, member_id) -> Dict[str, Any]:
    from backend.models.team import TeamMember
    try:
        m = db.query(TeamMember).filter(TeamMember.id == uuid.UUID(str(member_id))).first()
    except (ValueError, TypeError):
        return {}
    return dict(m.prefs or {}) if m is not None and isinstance(m.prefs, dict) else {}


def save_member_prefs(db: Session, member_id, key: str, value: Dict[str, Any]) -> None:
    from backend.models.team import TeamMember
    m = db.query(TeamMember).filter(TeamMember.id == uuid.UUID(str(member_id))).first()
    if m is None:
        return
    prefs = dict(m.prefs or {}) if isinstance(m.prefs, dict) else {}
    prefs[key] = value
    m.prefs = prefs
    db.commit()


# ───────────────────────────── продление мест (фоновый цикл) ─────────────────────────────

async def _notify_owner(owner_id, text: str) -> None:
    from backend.db.session import SessionLocal
    from backend.models.agent_config import AgentConfig
    from backend.services.owner_notifications import _send
    db = SessionLocal()
    try:
        agent = (db.query(AgentConfig).filter(AgentConfig.user_id == owner_id)
                 .order_by(AgentConfig.created_at.asc()).first())
        if agent is not None:
            await _send(agent, db, text)
    except Exception as e:
        logger.warning(f"[TEAM] owner notify failed: {e}")
    finally:
        db.close()


def renew_due_seats(now: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Продлить места, у которых кончился срок. Каждый сотрудник — своей транзакцией под блокировкой
    строки (SKIP LOCKED): воркеров несколько, место оплачивается один раз. Вернёт счётчики и
    список уведомлений владельцам [(owner_id, текст)].
    """
    from backend.db.session import SessionLocal
    from backend.models.team import TeamMember
    from backend.models.user import User
    now = now or _now()
    out: Dict[str, Any] = {"renewed": 0, "disabled": 0, "notify": []}
    db = SessionLocal()
    try:
        ids = [r[0] for r in db.query(TeamMember.id).filter(
            TeamMember.is_active.is_(True), TeamMember.paid_until.isnot(None), TeamMember.paid_until <= now,
        ).order_by(TeamMember.paid_until.asc()).limit(500).all()]
        db.rollback()
        for mid in ids:
            try:
                m = (db.query(TeamMember).filter(
                    TeamMember.id == mid, TeamMember.is_active.is_(True), TeamMember.paid_until <= now)
                    .with_for_update(skip_locked=True).first())
                if m is None:
                    db.rollback()
                    continue
                owner = db.query(User).filter(User.id == m.owner_id).first()
                free = owner is not None and owner_is_free(owner)
                if owner is None or (not owner_plan_ok(owner) and not free):
                    m.is_active, m.status_reason = False, "plan"
                    m.token_version = int(m.token_version or 1) + 1
                    if owner is not None:
                        from backend.services import activity
                        activity.log(db, owner.id, "team.deactivate", "team", f"{m.name} · тариф закончился",
                                     object_id=mid, actor=activity._actor("system"))
                    db.commit()
                    invalidate(mid)
                    out["disabled"] += 1
                    if owner is not None:
                        out["notify"].append((str(owner.id), f"👤 Сотрудник «{m.name}» отключён: закончился тариф. "
                                              "Продлите тариф и включите сотрудника в Настройках → Сотрудники."))
                    continue
                name = m.name
                terms = None if free else included_terms(db, owner)
                result = pay_seat(db, owner.id, m, now=now, renewal=True)
                if result == "ok":
                    out["renewed"] += 1
                    continue
                m = db.query(TeamMember).filter(TeamMember.id == mid).with_for_update().first()
                if m is None:
                    db.rollback()
                    continue
                reason = {"over_limit": "limit", "plan_ended": "plan"}.get(result, "unpaid")
                m.is_active, m.status_reason = False, reason
                m.token_version = int(m.token_version or 1) + 1
                from backend.services import activity
                activity.log(db, owner.id, "team.deactivate", "team",
                             f"{name} · " + {"limit": "лимит тарифа", "plan": "тариф закончился"}.get(reason, "не хватило денег на место"),
                             object_id=mid, actor=activity._actor("system"))
                db.commit()
                invalidate(mid)
                out["disabled"] += 1
                if reason == "limit" and terms:
                    from backend.services.plan_catalog import upto
                    text_ = (f"👤 Сотрудник «{name}» отключён: в тарифе {terms.get('plan_name')} — до "
                             f"{upto(terms.get('limit') or 0)}. Перейдите на тариф больше или выключите другого "
                             "сотрудника и включите этого в разделе «Сотрудники».")
                elif reason == "plan":
                    text_ = (f"👤 Сотрудник «{name}» отключён: закончился тариф. Продлите тариф и включите "
                             "сотрудника в разделе «Сотрудники».")
                else:
                    text_ = (f"👤 Сотрудник «{name}» отключён: на кошельке не хватило {TEAM_SEAT_SOM} сом на "
                             "продление места. Пополните кошелёк и включите сотрудника в Настройках → Сотрудники.")
                out["notify"].append((str(owner.id), text_))
            except Exception as e:
                db.rollback()
                logger.error(f"[TEAM] renew {mid}: {e}")
    finally:
        db.close()
    if out["renewed"] or out["disabled"]:
        logger.info(f"[TEAM] seats renewed={out['renewed']} disabled={out['disabled']}")
    return out


async def start_team_seats_loop() -> None:
    logger.info(f"[TEAM] seats loop started (every {RENEW_TICK_SECONDS}s)")
    await asyncio.sleep(60)
    while True:
        try:
            res = await asyncio.to_thread(renew_due_seats)
            for owner_id, text in res.get("notify") or []:
                await _notify_owner(owner_id, text)
        except Exception as e:
            logger.error(f"[TEAM] seats loop error: {e}")
        await asyncio.sleep(RENEW_TICK_SECONDS)
