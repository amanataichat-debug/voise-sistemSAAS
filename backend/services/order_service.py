"""
Заказы: оформление, статусы, склад, оповещения (ветка 1811-niche-admin-speed).

Одна реализация на все входы — страница «Заказы» владельца и сотрудников (/api/orders), бот в
переписке (инструменты create_order / list_orders / update_order, services/order_tools.py) и
голосовой помощник владельца (get_orders). Правила везде одни:

  • номер заказа — по порядку у владельца, с 1001 («№ 1024»); выдаётся под транзакционной
    блокировкой владельца (pg_advisory_xact_lock), два заказа одновременно не получат один номер;
  • позиция — из каталога (agent_knowledge_entries, kind=product: по id или по названию словами)
    или свободной строкой (только владелец/сотрудник; бот берёт только то, что есть в каталоге);
    у позиций с размерами/цветами указывается вариант, бот не продаёт то, чего нет в наличии;
  • остаток каталога резервируется сразу при оформлении (последнюю шубу не продадут дважды) и
    возвращается при отмене; события склада («закончился», «осталось мало») — владельцу, как при
    правке каталога;
  • статусы: new (новый) → confirmed (подтверждён) → packed (собран / готовится) → delivering
    (в пути) → done (выдан), cancelled (отменён). Самовывоз: packed = «готов, можно забирать»;
  • клиент заказа — карточка CRM (по id, по телефону или новая): новый клиент → стадия «В работе»
    (active), выданный заказ → «Успех» (success), если этапы есть в воронке;
  • сообщения клиенту о статусе (принят, готов к выдаче, передан курьеру) — текстом кода, в мессенджер,
    где клиент писал последним, один раз на статус; выключаются настройкой notify_client.
"""

from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy import func, or_, text
from sqlalchemy.orm import Session

from backend.models.order import OPEN_STATUSES, ORDER_STATUSES, Order, OrderSettings

logger = logging.getLogger(__name__)

BISHKEK = timezone(timedelta(hours=6))
FIRST_NUMBER = 1001
MAX_ITEMS = 50
MAX_QTY = 999
DEFAULT_SETTINGS = {
    "notify_client": True,       # сообщать клиенту: принят, готов к выдаче, передан курьеру
    "delivery_fee": 0,           # доставка, сом (0 — бесплатно / не считаем)
    "free_delivery_from": 0,     # бесплатная доставка от суммы, сом (0 — нет)
    "pickup_address": "",        # откуда забирать при самовывозе
    "delivery_note": "",         # условия доставки словами, когда её цену считает не магазин (такси, Яндекс)
    "payment_note": "",          # как оплатить (номер карты / QR) — в сообщение «принят»
    "min_order": 0,              # минимальный заказ на доставку, сом (0 — нет)
    "delivery_zones": [],        # [{name, words: [районы, улицы], fee, eta}] — цена и время доставки по району
    # Оплата по QR (05.12.2026, order_payment): QR ставит только загрузка файла (/settings/qr), не PUT
    "pay_qr_file_id": "",
    "pay_recipient_name": "",    # получатель перевода, как в банке («Айгерим Т.») — по нему код сверяет чек
    "pay_recipient_phone": "",   # номер, на который приходят переводы (в чеке бывает частично скрыт)
    "pay_first": False,          # кухня готовит заказ с оплатой по QR/переводом только после оплаты
}
ZONES_MAX = 20
STATUS_TITLES = {"new": "Новый", "confirmed": "Подтверждён", "packed": "Собран", "delivering": "В пути",
                 "done": "Выдан", "cancelled": "Отменён"}
# Еда (05.12.2026, владелец: «кухня видит заказ, принимает, готовит, отправляет на доставку»): «Принять» на кухне =
# заказ сразу «Готовится», «Готово» = «Готов» (самовывоз — можно забирать, доставка — ждёт курьера), дальше «В пути».
# Раньше «Собран» у еды звался «Готовится», и клиенту самовывоза в этот момент уходило «готов, можно забирать».
FOOD_TITLES = {**STATUS_TITLES, "confirmed": "Готовится", "packed": "Готов"}
PAYMENT_TITLES = {"cash": "наличными", "card": "картой", "transfer": "переводом", "qr": "по QR"}
PAYMENT_TITLES_KY = {"cash": "накталай", "card": "карта менен", "transfer": "которуу менен", "qr": "QR аркылуу"}
NOTIFY_ON = ("confirmed", "packed", "delivering", "done")


class OrderError(ValueError):
    """Понятная причина отказа (уходит владельцу, сотруднику или боту как есть)."""


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fmt_local(dt: Optional[datetime]) -> str:
    dt = _aware(dt)
    if dt is None:
        return ""
    loc = dt.astimezone(BISHKEK)
    today = now_utc().astimezone(BISHKEK).date()
    hm = loc.strftime("%H:%M")
    if loc.date() == today:
        return f"сегодня {hm}"
    if loc.date() == today - timedelta(days=1):
        return f"вчера {hm}"
    return f"{loc.day:02d}.{loc.month:02d} {hm}"


def money(v) -> str:
    try:
        x = float(v or 0)
    except (TypeError, ValueError):
        x = 0.0
    s = f"{x:,.0f}" if abs(x - round(x)) < 0.005 else f"{x:,.2f}"
    return s.replace(",", " ") + " сом"


def is_food(user) -> bool:
    try:
        from backend.services import niche_presets
        return niche_presets.preset(getattr(user, "business_niche", None)).get("group") == "food"
    except Exception:
        return False


def status_titles(user) -> Dict[str, str]:
    return FOOD_TITLES if is_food(user) else STATUS_TITLES


def orders_enabled(user) -> bool:
    try:
        from backend.services.business_profile import modules_of
        return bool(user is not None and modules_of(user).get("orders"))
    except Exception:
        return False


# ───────────────────────────── настройки ─────────────────────────────

def get_settings(db: Session, user_id) -> Dict[str, Any]:
    row = db.query(OrderSettings).filter(OrderSettings.user_id == user_id).first()
    out = dict(DEFAULT_SETTINGS)
    if row is not None and isinstance(row.data, dict):
        out.update({k: v for k, v in row.data.items() if k in DEFAULT_SETTINGS})
    return out


def clean_zones(raw) -> List[Dict[str, Any]]:
    """Зоны доставки (05.12.2026, суши-доставка: «Джал — 200 сом, 40–60 мин; Асанбай — 300»): название, слова,
    по которым узнаём район в адресе (районы, микрорайоны, улицы), цена доставки и примерное время."""
    out = []
    for z in (raw if isinstance(raw, list) else [])[:ZONES_MAX]:
        if not isinstance(z, dict):
            continue
        name = " ".join(str(z.get("name") or "").split())[:60]
        words = z.get("words")
        if isinstance(words, str):
            words = re.split(r"[,;\n]+", words)
        words = [" ".join(str(w).split())[:40] for w in (words or []) if str(w).strip()][:30]
        if not words and name:
            words = [name]
        if not words:
            continue
        try:
            fee = max(0.0, min(float(str(z.get("fee") or 0).replace(",", ".")), 1_000_000.0))
        except (TypeError, ValueError):
            raise OrderError(f"Цена доставки в зоне «{name or words[0]}» — числом")
        out.append({"name": name or words[0], "words": words, "fee": fee,
                    "eta": " ".join(str(z.get("eta") or "").split())[:40]})
    return out


def _norm_place(text: str) -> str:
    return " ".join(str(text or "").lower().replace("ё", "е").split())


def zone_for(cfg: Dict[str, Any], address: Optional[str]) -> Optional[Dict[str, Any]]:
    """Зона доставки по адресу: слово зоны — с начала слова в адресе («Джал» → «мкр Джал-23», «7 мкр» → «7 мкр, 15»)."""
    addr = _norm_place(address)
    if not addr:
        return None
    for z in (cfg or {}).get("delivery_zones") or []:
        for w in z.get("words") or []:
            w = _norm_place(w)
            if w and re.search(r"(?<![0-9a-zа-яңөү])" + re.escape(w), addr):
                return z
    return None


def delivery_text(cfg: Dict[str, Any]) -> str:
    """Условия доставки словами — для знаний агента на звонке и в переписке. Пусто, если ничего не задано."""
    cfg = cfg or {}
    lines = []
    fee, free = float(cfg.get("delivery_fee") or 0), float(cfg.get("free_delivery_from") or 0)
    zones = cfg.get("delivery_zones") or []
    if zones:
        for z in zones[:ZONES_MAX]:
            words = [w for w in (z.get("words") or []) if _norm_place(w) != _norm_place(z.get("name"))]
            lines.append(f"- {z.get('name')}" + (f" ({', '.join(words[:8])})" if words else "") + f": {money(z.get('fee') or 0)}"
                         + (f", обычно {z['eta']}" if z.get("eta") else ""))
        lines.append(f"- Остальные адреса: {money(fee)}" if fee else "- Остальные адреса: уточняет администратор")
    elif fee:
        lines.append(f"- Доставка: {money(fee)}")
    elif cfg.get("delivery_note"):
        lines.append(f"- Доставка: {str(cfg['delivery_note']).strip()[:200]}")
    if free:
        lines.append(f"- Бесплатная доставка от {money(free)}")
    if float(cfg.get("min_order") or 0):
        lines.append(f"- Минимальный заказ на доставку: {money(cfg['min_order'])}")
    if cfg.get("pickup_address"):
        lines.append(f"- Самовывоз: {str(cfg['pickup_address']).strip()[:200]}")
    return ("\n\n## Доставка\n" + "\n".join(lines)) if lines else ""


def min_order_error(sub: float, delivery_type: str, cfg: Dict[str, Any]) -> Optional[str]:
    need = float((cfg or {}).get("min_order") or 0)
    if delivery_type == "delivery" and need and sub < need:
        return (f"Минимальный заказ на доставку — {money(need)}, сейчас {money(sub)}: не хватает {money(need - sub)}. "
                "Предложи клиенту что-нибудь добавить или самовывоз")
    return None


def save_settings(db: Session, user_id, patch: Dict[str, Any], internal: bool = False) -> Dict[str, Any]:
    cur = get_settings(db, user_id)
    for k, v in (patch or {}).items():
        if k not in DEFAULT_SETTINGS or v is None:
            continue
        if k == "pay_qr_file_id" and not internal:
            continue                         # QR — только загрузкой файла: чужой id сюда не подсунуть
        if k in ("notify_client", "pay_first"):
            cur[k] = bool(v)
        elif k in ("delivery_fee", "free_delivery_from", "min_order"):
            try:
                cur[k] = max(0.0, min(float(v), 1_000_000.0))
            except (TypeError, ValueError):
                raise OrderError("Укажите сумму числом")
        elif k == "delivery_zones":
            cur[k] = clean_zones(v)
        else:
            cur[k] = str(v).strip()[:400]
    row = db.query(OrderSettings).filter(OrderSettings.user_id == user_id).first()
    if row is None:
        db.add(OrderSettings(user_id=user_id, data=cur))
    else:
        row.data = cur
    db.flush()
    return cur


# ───────────────────────────── каталог ─────────────────────────────

def products(db: Session, user_id, query: Optional[str] = None, limit: int = 30) -> List[Any]:
    """Позиции каталога для заказа: активные, по запросу — подходящие по названию и характеристикам."""
    from backend.models.agent_knowledge import AgentKnowledgeEntry
    q = (db.query(AgentKnowledgeEntry)
         .filter(AgentKnowledgeEntry.user_id == user_id, AgentKnowledgeEntry.kind == "product",
                 AgentKnowledgeEntry.is_active.is_(True)))
    rows = q.order_by(AgentKnowledgeEntry.collection, AgentKnowledgeEntry.title).limit(2000).all()
    query = (query or "").strip().lower()
    if not query:
        return rows[:limit]
    words = [w for w in re.split(r"[^\wёңөү-]+", query) if len(w) >= 2]
    scored = []
    for e in rows:
        title = (e.title or "").lower()
        hay = " ".join([title, (e.keywords or "").lower(), (e.collection or "").lower(),
                        " ".join(str(v).lower() for v in (e.attributes or {}).values() if not isinstance(v, (dict, list)))])
        score = 20 if query == title else (10 if query in title else 0)
        score += sum(3 if w in title else (2 if w[:5] in hay else 0) for w in words)
        if score:
            scored.append((score, e))
    scored.sort(key=lambda x: -x[0])
    return [e for _, e in scored[:limit]]


def find_product(db: Session, user_id, entry_id=None, query: Optional[str] = None):
    from backend.models.agent_knowledge import AgentKnowledgeEntry
    if entry_id:
        try:
            eid = uuid.UUID(str(entry_id))
        except (ValueError, TypeError):
            eid = None
        if eid:
            e = db.query(AgentKnowledgeEntry).filter(AgentKnowledgeEntry.id == eid, AgentKnowledgeEntry.user_id == user_id,
                                                     AgentKnowledgeEntry.kind == "product").first()
            if e:
                return e
    if not (query or "").strip():
        return None
    found = products(db, user_id, query, limit=2)
    return found[0] if found else None


def product_to_dict(e) -> Dict[str, Any]:
    from backend.services import catalog_service
    variants = [v for v in (e.variants or []) if isinstance(v, dict)]
    return {
        "id": str(e.id), "title": e.title, "price": e.price, "currency": e.currency or "KGS",
        "collection": e.collection or "", "in_stock": bool(e.in_stock), "stock_qty": e.stock_qty,
        "sizes": catalog_service.sizes_in_stock(e) if variants else list(e.sizes or []),
        "colors": catalog_service.colors_in_stock(e) if variants else [],
        "variants": [{"size": v.get("size") or "", "color": v.get("color") or "", "qty": int(v.get("qty") or 0)} for v in variants],
    }


def _norm(s) -> str:
    return " ".join(str(s or "").lower().replace("ё", "е").split())


def _variant(row, size: str, color: str) -> Optional[Dict[str, Any]]:
    for v in (row.variants or []):
        if (not size or _norm(v.get("size")) == _norm(size)) and (not color or _norm(v.get("color")) == _norm(color)):
            return v
    return None


def clean_items(db: Session, user, raw_items, strict: bool) -> List[Dict[str, Any]]:
    """
    Позиции заказа: из каталога (по id или названию) или свободной строкой. strict (бот): только
    каталог, вариант обязателен, если у позиции есть размеры/цвета, и он должен быть в наличии.
    """
    if not isinstance(raw_items, list) or not raw_items:
        raise OrderError("В заказе нет позиций")
    out: List[Dict[str, Any]] = []
    for raw in raw_items[:MAX_ITEMS]:
        if not isinstance(raw, dict):
            continue
        try:
            qty = int(float(raw.get("qty") or raw.get("quantity") or 1))
        except (TypeError, ValueError):
            qty = 1
        qty = max(1, min(qty, MAX_QTY))
        size = " ".join(str(raw.get("size") or "").split())[:20]
        color = " ".join(str(raw.get("color") or "").split())[:40]
        name = " ".join(str(raw.get("title") or raw.get("name") or raw.get("product") or "").split())[:300]
        row = find_product(db, user.id, raw.get("entry_id") or raw.get("product_id"), name)
        price = raw.get("price")
        try:
            price = None if price in (None, "") else max(0.0, float(price))
        except (TypeError, ValueError):
            raise OrderError("Цена позиции — числом")
        if row is None:
            if strict:
                raise OrderError(f"Не нашёл «{name or 'позицию'}» в каталоге — уточните у клиента, что именно он хочет")
            if not name:
                raise OrderError("У позиции нет названия")
            out.append({"entry_id": None, "title": name, "size": size, "color": color, "qty": qty,
                        "price": price if price is not None else 0.0})
            continue
        if row.variants:
            v = _variant(row, size, color)
            sizes = sorted({x.get("size") for x in row.variants if x.get("size")})
            colors = sorted({x.get("color") for x in row.variants if x.get("color")})
            if strict and ((sizes and not size) or (colors and not color and len(colors) > 1)):
                need = "размер" if sizes and not size else "цвет"
                raise OrderError(f"У «{row.title}» нужно уточнить {need}: "
                                 + ", ".join(x for x in (sizes if need == 'размер' else colors) if x))
            if v is None and (size or color) and strict:
                raise OrderError(f"У «{row.title}» нет варианта «{' '.join(x for x in (size, color) if x)}»")
            if v is None and not strict and len(row.variants) == 1:
                v = row.variants[0]   # единственный вариант — выбирать нечего
            if v is not None:
                size = size or v.get("size") or ""
                color = color or v.get("color") or ""
                if strict and int(v.get("qty") or 0) < qty:
                    left = int(v.get("qty") or 0)
                    raise OrderError(f"«{row.title}» ({' '.join(x for x in (size, color) if x)}) — "
                                     + (f"осталось только {left} шт." if left else "нет в наличии"))
        elif strict and (not row.in_stock or (row.stock_qty is not None and row.stock_qty < qty)):
            left = int(row.stock_qty or 0) if row.stock_qty is not None else 0
            raise OrderError(f"«{row.title}» — " + (f"осталось только {left} шт." if left else "нет в наличии"))
        out.append({"entry_id": str(row.id), "title": row.title, "size": size, "color": color, "qty": qty,
                    "price": price if price is not None else float(row.price or 0)})
    if not out:
        raise OrderError("В заказе нет позиций")
    return out


def _adjust_stock(db: Session, items: List[Dict[str, Any]], sign: int) -> List[Tuple[Any, str]]:
    """Остаток каталога: sign=-1 — зарезервировать, +1 — вернуть. События склада — владельцу."""
    from backend.models.agent_knowledge import AgentKnowledgeEntry
    from backend.services import catalog_service
    events: List[Tuple[Any, str]] = []
    for it in items or []:
        if not it.get("entry_id"):
            continue
        try:
            eid = uuid.UUID(str(it["entry_id"]))
        except (ValueError, TypeError):
            continue
        row = db.query(AgentKnowledgeEntry).filter(AgentKnowledgeEntry.id == eid).with_for_update().first()
        if row is None:
            continue
        before = catalog_service.stock_state(row)
        q = int(it.get("qty") or 1)
        if row.variants:
            if not it.get("size") and not it.get("color"):
                continue   # вариант не указан (владелец не выбрал размер) — не угадываем, какой списать
            variants = [dict(v) for v in row.variants]
            hit = None
            for v in variants:
                if (not it.get("size") or _norm(v.get("size")) == _norm(it.get("size"))) and \
                        (not it.get("color") or _norm(v.get("color")) == _norm(it.get("color"))):
                    hit = v
                    break
            if hit is None:
                continue
            hit["qty"] = max(0, int(hit.get("qty") or 0) + sign * q)
            row.variants = variants
            catalog_service.apply_variants(row)
        elif row.stock_qty is not None:
            row.stock_qty = max(0, int(row.stock_qty) + sign * q)
            row.in_stock = row.stock_qty > 0
        else:
            continue
        ev = catalog_service.stock_event(before, row)
        if ev:
            events.append((row, ev))
    return events


def _notify_stock(db: Session, user_id, events) -> None:
    if not events:
        return
    try:
        from backend.services import catalog_service
        agent = _first_agent(db, user_id)
        if agent is not None:
            catalog_service.schedule_stock_notify(agent.id, events)
    except Exception as e:
        logger.warning(f"[ORDERS] stock notify skipped: {e}")


def _first_agent(db: Session, user_id):
    from backend.models.agent_config import AgentConfig
    return db.query(AgentConfig).filter(AgentConfig.user_id == user_id).order_by(AgentConfig.created_at).first()


# ───────────────────────────── суммы и номер ─────────────────────────────

def totals(items: List[Dict[str, Any]], delivery_type: str, cfg: Dict[str, Any],
           delivery_fee: Optional[float] = None, discount: float = 0, address: Optional[str] = None) -> Tuple[float, float, float]:
    sub = round(sum(float(i.get("price") or 0) * int(i.get("qty") or 1) for i in items), 2)
    if delivery_type != "delivery":
        fee = 0.0
    elif delivery_fee is not None:
        fee = max(0.0, float(delivery_fee))
    else:
        zone = zone_for(cfg, address)
        fee = float(zone["fee"]) if zone is not None else float(cfg.get("delivery_fee") or 0)
        free_from = float(cfg.get("free_delivery_from") or 0)
        if free_from and sub >= free_from:
            fee = 0.0
    disc = max(0.0, min(float(discount or 0), sub))
    return sub, fee, round(sub + fee - disc, 2)


def _next_number(db: Session, user_id) -> int:
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"orders:{user_id}"})
    cur = db.execute(text("SELECT max(number) FROM orders WHERE user_id = :u"), {"u": str(user_id)}).scalar()
    return max(int(cur or 0) + 1, FIRST_NUMBER)


def _stage(db: Session, contact, key: str, only_from: Iterable[str]) -> None:
    """Стадия CRM клиента: только если она есть в воронке и клиент сейчас на одной из only_from."""
    if contact is None or (contact.status or "new") not in set(only_from):
        return
    try:
        from backend.core.pipeline_stages import get_agent_stage_keys
        from backend.models.agent_config import AgentConfig
        agent = db.query(AgentConfig).filter(AgentConfig.id == contact.agent_config_id).first()
        if agent is not None and key in get_agent_stage_keys(agent):
            contact.status = key
    except Exception as e:
        logger.warning(f"[ORDERS] stage not moved: {e}")


# ───────────────────────────── заказ ─────────────────────────────

def create_order(db: Session, user, *, items, contact_id=None, client_name: Optional[str] = None,
                 client_phone: Optional[str] = None, delivery_type: str = "delivery", address: Optional[str] = None,
                 delivery_when: Optional[str] = None, payment_method: Optional[str] = None, note: Optional[str] = None,
                 source: str = "owner", channel: Optional[str] = None, created_by: Optional[str] = None,
                 delivery_fee: Optional[float] = None, discount: float = 0, paid: bool = False) -> Order:
    """Оформить заказ. Бот (source=bot) — строго по каталогу и наличию, с адресом для доставки."""
    from backend.services import booking_service as bs
    from backend.utils.phone import normalize_phone_e164
    strict = source == "bot"
    delivery_type = "pickup" if str(delivery_type or "").lower() in ("pickup", "самовывоз") else "delivery"
    clean = clean_items(db, user, items, strict)
    address = (address or "").strip()[:1000] or None
    if strict and delivery_type == "delivery" and not address:
        raise OrderError("Для доставки нужен адрес — спросите у клиента, куда привезти")
    phone = normalize_phone_e164(client_phone) if client_phone else None
    if client_phone and not phone and strict:
        raise OrderError("Проверьте номер телефона клиента")
    if payment_method and payment_method not in PAYMENT_TITLES:
        payment_method = None
    contact = bs.resolve_contact(db, user.id, contact_id, client_name, phone)
    client_name = remember_order_name(contact, client_name)
    cfg = get_settings(db, user.id)
    sub, fee, total = totals(clean, delivery_type, cfg, delivery_fee, discount, address)
    if strict and min_order_error(sub, delivery_type, cfg):
        raise OrderError(min_order_error(sub, delivery_type, cfg))
    number = _next_number(db, user.id)
    real_phone = phone or (contact.phone if contact is not None and str(contact.phone or "").startswith("+") else None)
    o = Order(user_id=user.id, number=number, contact_id=contact.id if contact else None,
              client_name=(client_name or (contact.name if contact else None) or "")[:200] or None,
              client_phone=real_phone, status="new", items=clean, subtotal=sub, delivery_fee=fee,
              discount=max(0.0, float(discount or 0)), total=total, delivery_type=delivery_type, address=address,
              delivery_when=(delivery_when or "").strip()[:120] or None, payment_method=payment_method, paid=bool(paid), paid_at=now_utc() if paid else None,
              source=source, channel=channel, created_by=(created_by or None) and str(created_by)[:120],
              note=(note or "").strip()[:2000] or None, stock_reserved=True)
    db.add(o)
    events = _adjust_stock(db, clean, -1)
    _stage(db, contact, "active", ("new",))
    db.flush()
    _notify_stock(db, user.id, events)
    return o


def get_order(db: Session, user_id, order_id) -> Order:
    try:
        oid = uuid.UUID(str(order_id))
    except (ValueError, TypeError):
        raise OrderError("Заказ не найден")
    o = db.query(Order).filter(Order.id == oid, Order.user_id == user_id).first()
    if o is None:
        raise OrderError("Заказ не найден")
    return o


def find_by_number(db: Session, user_id, number) -> Optional[Order]:
    try:
        n = int(str(number).strip().lstrip("№#").strip())
    except (ValueError, TypeError):
        return None
    return db.query(Order).filter(Order.user_id == user_id, Order.number == n).first()


def set_status(db: Session, user, order_id, status: str, reason: Optional[str] = None) -> Tuple[Order, str]:
    """Сменить статус. Отмена возвращает остаток, возврат из отмены снова резервирует. → (заказ, прежний)."""
    if status not in ORDER_STATUSES:
        raise OrderError("Неизвестный статус заказа")
    o = get_order(db, user.id, order_id)
    prev = o.status
    if prev == status:
        return o, prev
    now = now_utc()
    events = []
    if status == "cancelled":
        if o.stock_reserved:
            events = _adjust_stock(db, o.items or [], +1)
            o.stock_reserved = False
        o.cancelled_at = now
        o.cancel_reason = (reason or "").strip()[:300] or None
    elif prev == "cancelled":
        if not o.stock_reserved:
            events = _adjust_stock(db, o.items or [], -1)
            o.stock_reserved = True
        o.cancelled_at = None
        o.cancel_reason = None
    if status == "confirmed" and not o.confirmed_at:
        o.confirmed_at = now
    if status == "done":
        o.done_at = now
        from backend.models.agent_contact import AgentContact
        contact = db.query(AgentContact).filter(AgentContact.id == o.contact_id).first() if o.contact_id else None
        _stage(db, contact, "success", ("new", "active"))
    elif prev == "done":
        o.done_at = None
    o.status = status
    db.flush()
    _notify_stock(db, user.id, events)
    return o, prev


EDITABLE = ("client_name", "client_phone", "address", "delivery_when", "delivery_type", "payment_method", "paid",
            "note", "delivery_fee", "discount")


def update_order(db: Session, user, order_id, data: Dict[str, Any]) -> Order:
    """Правка заказа: данные клиента и доставки, оплата, позиции (остаток пересчитывается)."""
    o = get_order(db, user.id, order_id)
    if o.status in ("done", "cancelled") and "items" in data:
        raise OrderError("Выданный или отменённый заказ не меняют — оформите новый")
    prev_type = o.delivery_type
    for k in EDITABLE:
        if k not in data or data[k] is None and k not in ("delivery_when", "address", "note", "payment_method"):
            continue
        v = data[k]
        if k == "delivery_type":
            o.delivery_type = "pickup" if v == "pickup" else "delivery"
        elif k == "payment_method":
            o.payment_method = v if v in PAYMENT_TITLES else None
        elif k == "paid":
            if bool(v) != bool(o.paid):
                o.paid_at = now_utc() if v else None
                if not v and isinstance(o.payment_info, dict) and o.payment_info.get("status") == "ok":
                    o.payment_info = dict(o.payment_info, status="unmarked")   # владелец снял оплату руками
            o.paid = bool(v)
        elif k in ("delivery_fee", "discount"):
            try:
                setattr(o, k, max(0.0, float(v or 0)))
            except (TypeError, ValueError):
                raise OrderError("Сумма — числом")
        elif k == "client_phone":
            from backend.utils.phone import normalize_phone_e164
            o.client_phone = normalize_phone_e164(v) if v else None
        else:
            limit = {"client_name": 200, "delivery_when": 120}.get(k, 2000)
            setattr(o, k, (str(v or "").strip()[:limit]) or None)
    events = []
    if "items" in data and data["items"] is not None:
        new_items = clean_items(db, user, data["items"], strict=False)
        if o.stock_reserved:
            events += _adjust_stock(db, o.items or [], +1)
        events += _adjust_stock(db, new_items, -1)
        o.items = new_items
        o.stock_reserved = True
    cfg = get_settings(db, user.id)
    # Доставка: задали руками — как задали; была доставка и осталась — прежняя сумма; иначе — по настройкам
    if "delivery_fee" in data and data["delivery_fee"] is not None:
        fee_arg = o.delivery_fee
    elif "address" in data and (cfg.get("delivery_zones") or []):
        fee_arg = None                      # новый адрес — цена доставки по его зоне
    elif o.delivery_type == "delivery" and prev_type == "delivery":
        fee_arg = o.delivery_fee
    else:
        fee_arg = None
    o.subtotal, o.delivery_fee, o.total = totals(o.items or [], o.delivery_type, cfg, fee_arg, o.discount or 0, o.address)
    db.flush()
    _notify_stock(db, user.id, events)
    return o


def list_orders(db: Session, user_id, *, status: Optional[str] = None, q: Optional[str] = None, contact_id=None,
                since: Optional[datetime] = None, until: Optional[datetime] = None, limit: int = 100,
                offset: int = 0) -> Tuple[List[Order], int]:
    qs = db.query(Order).filter(Order.user_id == user_id)
    if status == "open":
        qs = qs.filter(Order.status.in_(OPEN_STATUSES))
    elif status in ORDER_STATUSES:
        qs = qs.filter(Order.status == status)
    if contact_id:
        try:
            qs = qs.filter(Order.contact_id == uuid.UUID(str(contact_id)))
        except (ValueError, TypeError):
            return [], 0
    if since is not None:
        qs = qs.filter(Order.created_at >= since)
    if until is not None:
        qs = qs.filter(Order.created_at < until)
    q = (q or "").strip()
    if q:
        digits = re.sub(r"\D", "", q)
        like = f"%{q.lower()}%"
        cond = "(lower(coalesce(client_name,'')) LIKE :lk OR lower(coalesce(address,'')) LIKE :lk OR lower(CAST(items AS text)) LIKE :lk"
        params = {"lk": like}
        if digits:
            cond += " OR CAST(number AS text) = :num OR regexp_replace(coalesce(client_phone,''), '\\D', '', 'g') LIKE :ph"
            params.update({"num": digits, "ph": f"%{digits[-9:]}%"})
        qs = qs.filter(text(cond + ")").bindparams(**params))
    total = qs.count()
    rows = qs.order_by(Order.created_at.desc()).offset(max(0, offset)).limit(max(1, min(limit, 500))).all()
    return rows, total


def counts(db: Session, user_id) -> Dict[str, int]:
    """Сколько заказов в каждом открытом статусе + выдано и отменено сегодня (по Бишкеку)."""
    start = datetime.combine(now_utc().astimezone(BISHKEK).date(), datetime.min.time(), BISHKEK).astimezone(timezone.utc)
    row = db.execute(text("""
        SELECT count(*) FILTER (WHERE status = 'new') AS new,
               count(*) FILTER (WHERE status = 'confirmed') AS confirmed,
               count(*) FILTER (WHERE status = 'packed') AS packed,
               count(*) FILTER (WHERE status = 'delivering') AS delivering,
               count(*) FILTER (WHERE status = 'done' AND done_at >= :t) AS done_today,
               count(*) FILTER (WHERE status = 'cancelled' AND cancelled_at >= :t) AS cancelled_today,
               count(*) FILTER (WHERE created_at >= :t AND status <> 'cancelled') AS today
        FROM orders WHERE user_id = :u
    """), {"u": str(user_id), "t": start}).mappings().first() or {}
    return {k: int(v or 0) for k, v in dict(row).items()}


def items_text(items: List[Dict[str, Any]], limit: int = 4) -> str:
    parts = []
    for it in (items or [])[:limit]:
        var = ", ".join(x for x in (it.get("size"), it.get("color")) if x)
        parts.append(f"{it.get('title')}" + (f" ({var})" if var else "") + (f" × {it.get('qty')}" if int(it.get("qty") or 1) > 1 else ""))
    more = len(items or []) - limit
    return "; ".join(parts) + (f" и ещё {more}" if more > 0 else "")


def order_to_dict(o: Order, titles: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    titles = titles or STATUS_TITLES
    created = _aware(o.created_at)
    return {
        "id": str(o.id), "number": o.number, "label": f"№ {o.number}", "status": o.status,
        "status_title": titles.get(o.status, o.status), "items": o.items or [], "items_text": items_text(o.items or []),
        "items_count": sum(int(i.get("qty") or 1) for i in (o.items or [])),
        "subtotal": o.subtotal, "delivery_fee": o.delivery_fee, "discount": o.discount, "total": o.total,
        "currency": o.currency or "KGS", "delivery_type": o.delivery_type, "address": o.address,
        "delivery_when": o.delivery_when, "payment_method": o.payment_method,
        "payment_title": PAYMENT_TITLES.get(o.payment_method or "", ""), "paid": bool(o.paid),
        "contact_id": str(o.contact_id) if o.contact_id else None, "client_name": o.client_name,
        "client_phone": o.client_phone, "source": o.source, "channel": o.channel, "created_by": o.created_by,
        "note": o.note, "cancel_reason": o.cancel_reason,
        "created_at": created.isoformat() if created else None, "created_label": fmt_local(created),
        "done_at": _aware(o.done_at).isoformat() if o.done_at else None,
        "confirmed_at": _aware(o.confirmed_at).isoformat() if getattr(o, "confirmed_at", None) else None,
        "client_notified": o.client_notified or [],
        "paid_at": _aware(o.paid_at).isoformat() if getattr(o, "paid_at", None) else None,
        "pay_online": (o.payment_method or "") in ("qr", "transfer"),
        "payment_check": _payment_check(getattr(o, "payment_info", None)),
    }


def _payment_check(info) -> Optional[Dict[str, Any]]:
    """Что показала проверка чека агентом — для карточки заказа и «Кухни» (без отпечатка чека)."""
    if not isinstance(info, dict) or not info.get("status"):
        return None
    return {k: info.get(k) for k in ("status", "amount", "date", "checked_at", "problems", "file_id")}


RECENT_ORDERS_DAYS = 7


def _digits9(phone) -> str:
    d = re.sub(r"\D", "", str(phone or ""))
    return d[-9:] if len(d) >= 9 else ""


def contact_orders(db: Session, user_id, contact=None, phone: Optional[str] = None, days: int = 180,
                   limit: int = 60) -> List[Order]:
    """Заказы клиента (не отменённые), новые первыми: по карточке или по номеру (последние 9 цифр) — заказ мог прийти
    со звонка без карточки или с другой карточки того же номера."""
    digits = {d for d in (_digits9(phone), _digits9(getattr(contact, "phone", None))) if d}
    cid = str(contact.id) if contact is not None else None
    if not digits and not cid:
        return []
    since = now_utc() - timedelta(days=days)
    q = db.query(Order).filter(Order.user_id == user_id, Order.created_at >= since, Order.status != "cancelled")
    conds = []
    if cid:
        conds.append(Order.contact_id == contact.id)
    for d in digits:
        conds.append(func.right(func.regexp_replace(func.coalesce(Order.client_phone, ""), r"\D", "", "g"), 9) == d)
    return q.filter(or_(*conds)).order_by(Order.created_at.desc()).limit(limit).all()


def _common(values, min_count: int = 1):
    from collections import Counter
    vals = [v for v in values if v]
    if not vals:
        return None
    v, n = Counter(vals).most_common(1)[0]
    return v if n >= min_count else None


def client_order_profile(db: Session, user_id, contact=None, phone: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Что клиент обычно заказывает (05.12.2026, владелец: «агент как продавец, который знает постоянного клиента»):
    сколько раз заказывал, что берёт чаще, обычный адрес, способ получения и оплаты, постоянные пожелания.
    Считается из заказов за полгода, ничего не хранит."""
    try:
        rows = contact_orders(db, user_id, contact, phone)
    except Exception as e:
        logger.warning(f"[ORDERS] профиль клиента не собран: {e}")
        db.rollback()
        return None
    if not rows:
        return None
    from collections import Counter
    top = Counter()
    for o in rows:
        for t in {str(i.get("title") or "").strip() for i in (o.items or [])}:
            if t:
                top[t] += 1
    deliv = [o for o in rows if o.delivery_type != "pickup"]
    notes = [_client_note(o) or (o.note if o.source != "bot" else "") for o in rows]
    return {
        "count": len(rows), "last": rows[0],
        "top": [t for t, n in top.most_common(3) if n >= 2 or len(rows) == 1][:3],
        "delivery_type": "pickup" if len(deliv) * 2 < len(rows) else "delivery",
        "address": _common([" ".join(str(o.address or "").split()) for o in deliv]),
        "payment": _common([o.payment_method for o in rows], 2 if len(rows) > 2 else 1),
        "note": _common([" ".join(str(n or "").split()) for n in notes], 2),
    }


def profile_text(profile: Optional[Dict[str, Any]]) -> str:
    if not profile:
        return ""
    n = profile["count"]
    word = "раза" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "раз"
    bits = [f"заказывал у вас {n} {word}" if n > 1 else "заказывал у вас один раз"]
    if profile["top"] and profile["count"] > 1:
        bits.append("чаще берёт: " + ", ".join(profile["top"]))
    if profile["delivery_type"] == "pickup":
        bits.append("обычно самовывоз")
    elif profile["address"]:
        bits.append(f"обычно доставка: {profile['address'][:120]}")
    if profile["payment"]:
        pay = PAYMENT_TITLES.get(profile["payment"], profile["payment"])
        bits.append("оплата обычно " + pay[:1].lower() + pay[1:])
    if profile["note"]:
        bits.append(f"обычно просит: {profile['note'][:80]}")
    return "Клиент " + "; ".join(bits) + "."


def repeat_items(o: Order) -> List[Dict[str, Any]]:
    """Позиции прошлого заказа для «как в прошлый раз»: id и название позиции, вариант, количество. Цены берутся
    из меню заново (могли измениться)."""
    out = []
    for i in o.items or []:
        title = str(i.get("title") or "").strip()
        if not title:
            continue
        out.append({"title": title, "entry_id": i.get("entry_id"), "qty": int(i.get("qty") or 1),
                    "size": i.get("size"), "color": i.get("color")})
    return out


def profile_card(db: Session, o: Order) -> Optional[Dict[str, Any]]:
    """Для карточки заказа: «заказывает N-й раз», что берёт чаще, обычный адрес, постоянные пожелания."""
    contact = None
    if o.contact_id:
        try:
            from backend.models.agent_contact import AgentContact
            contact = db.query(AgentContact).filter(AgentContact.id == o.contact_id).first()
        except Exception:
            db.rollback()
    p = client_order_profile(db, o.user_id, contact, o.client_phone)
    if not p or p["count"] < 2:
        return None
    pay = PAYMENT_TITLES.get(p["payment"] or "", "")
    return {"count": p["count"], "top": p["top"], "address": p["address"] if p["delivery_type"] != "pickup" else None,
            "pickup": p["delivery_type"] == "pickup", "payment": pay, "note": p["note"]}


def apply_repeat(db: Session, user_id, args: Dict[str, Any], raw: List[Dict[str, Any]], contact=None,
                 phone: Optional[str] = None) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Order]:
    """«Как в прошлый раз»: позиции последнего заказа клиента (+ то, что он добавил сейчас), а адрес, способ
    получения, оплату и пожелания — как в прошлый раз, если сейчас не назвал другие. Нет прошлых заказов —
    OrderError с подсказкой агенту."""
    rows = contact_orders(db, user_id, contact, phone, days=365, limit=1)
    if not rows:
        raise OrderError("Прошлых заказов этого клиента не нашёл — спроси, что он хочет заказать")
    last = rows[0]
    args = dict(args or {})
    if not args.get("delivery_type"):
        args["delivery_type"] = last.delivery_type
    if args.get("delivery_type") != "pickup" and not str(args.get("address") or "").strip() and last.address:
        args["address"] = last.address
    if not args.get("payment_method") and last.payment_method:
        args["payment_method"] = last.payment_method
    if not str(args.get("note") or "").strip():
        prev = _client_note(last) or (last.note if last.source != "bot" else "")
        if prev:
            args["note"] = prev
    return repeat_items(last) + list(raw or []), args, last


def contact_orders_line(db: Session, contact) -> str:
    """Недавние заказы клиента одной строкой — для звонка (05.12.2026, звонок d639b60a: клиент заказал и перезвонил,
    а агент снова «что вам приготовить?», будто заказа нет). Карточка или тот же номер (последние 9 цифр), 7 дней,
    кроме отменённых, до 3 штук + что клиент обычно берёт (полгода). Только данные — как вести разговор, решает
    инструкция."""
    if contact is None:
        return ""
    try:
        profile = client_order_profile(db, contact.user_id, contact)
        since = now_utc() - timedelta(days=RECENT_ORDERS_DAYS)
        rows = [o for o in contact_orders(db, contact.user_id, contact, days=RECENT_ORDERS_DAYS, limit=3)
                if _aware(o.created_at) is None or _aware(o.created_at) >= since]
    except Exception as e:
        logger.warning(f"[ORDERS] заказы клиента для звонка не собраны: {e}")
        db.rollback()
        return ""
    if not rows and not profile:
        return ""
    out = []
    if rows:
        parts = []
        for o in rows:
            bits = [f"№ {o.number} {fmt_local(_aware(o.created_at))}", items_text(o.items or [], limit=4), money(o.total)]
            bits.append("самовывоз" if o.delivery_type == "pickup" else ("доставка " + (o.delivery_when or "")).strip())
            if o.note:
                bits.append(f"пожелания: {o.note[:80]}")
            bits.append(f"статус «{STATUS_TITLES.get(o.status, o.status)}»")
            parts.append(", ".join(b for b in bits if b))
        out.append("Недавние заказы клиента: " + "; ".join(parts) + ". Если заказ сегодняшний и ещё не выдан — клиент, "
                   "скорее всего, звонит по нему (добавить, изменить, узнать время): начни с этого заказа, а не с «что "
                   "будете заказывать».")
    if profile:
        out.append(profile_text(profile) + " Просит «как в прошлый раз» / «то же самое» — place_order с repeat_last=true.")
    return " ".join(out)


CALL_BEFORE_ORDER = timedelta(minutes=45)
CALL_AFTER_ORDER = timedelta(minutes=3)


def order_call(db: Session, o: Order) -> Optional[Dict[str, Any]]:
    """Звонок, на котором приняли заказ: тот же клиент (последние 9 цифр номера), состоялся за 45 мин до заказа
    (или сразу после — заказ оформил разбор звонка). Владелец 05.12.2026: «чтобы в карточке заказа была запись
    звонка — послушать». Только для карточки одного заказа (в списке не считаем)."""
    digits = re.sub(r"\D", "", o.client_phone or "")[-9:]
    created = _aware(o.created_at)
    if len(digits) < 9 or created is None:
        return None
    try:
        from backend.models.sip_gateway import SipCall
        rows = (db.query(SipCall)
                .filter(SipCall.user_id == o.user_id, SipCall.answered_at.isnot(None),
                        SipCall.created_at >= created - CALL_BEFORE_ORDER,
                        SipCall.created_at <= created + CALL_AFTER_ORDER)
                .order_by(SipCall.created_at.desc()).limit(20).all())
    except Exception as e:
        logger.warning(f"[ORDERS] звонок заказа не найден: {e}")
        db.rollback()
        return None
    for c in rows:
        other = c.caller if c.direction == "inbound" else c.to_number
        if re.sub(r"\D", "", other or "")[-9:] != digits:
            continue
        meta = c.call_metadata or {}
        at = _aware(c.answered_at or c.created_at)
        return {"id": str(c.id), "record_url": c.recording_url, "duration_sec": round(c.duration_sec or 0),
                "direction": c.direction, "channel": "whatsapp" if meta.get("channel") == "whatsapp" else "phone",
                "at": at.isoformat() if at else None, "label": fmt_local(at)}
    return None


def next_status(o: Order) -> Optional[str]:
    """Следующий шаг заказа (большая кнопка на телефоне): самовывоз пропускает «в пути»."""
    flow = ["new", "confirmed", "packed", "done"] if o.delivery_type == "pickup" else \
        ["new", "confirmed", "packed", "delivering", "done"]
    if o.status not in flow:
        return None
    i = flow.index(o.status)
    return flow[i + 1] if i + 1 < len(flow) else None


def stats(db: Session, user_id, start: datetime, end: datetime) -> Dict[str, Any]:
    """Заказы за период: сколько, выручка (не отменённые), средний чек, выдано, отменено, топ позиций."""
    row = db.execute(text("""
        SELECT count(*) FILTER (WHERE status <> 'cancelled') AS orders,
               coalesce(sum(total) FILTER (WHERE status <> 'cancelled'), 0) AS revenue,
               count(*) FILTER (WHERE status = 'done') AS done,
               count(*) FILTER (WHERE status = 'cancelled') AS cancelled,
               count(*) FILTER (WHERE source = 'bot') AS by_bot,
               count(DISTINCT contact_id) FILTER (WHERE status <> 'cancelled') AS clients
        FROM orders WHERE user_id = :u AND created_at >= :a AND created_at < :b
    """), {"u": str(user_id), "a": start, "b": end}).mappings().first() or {}
    out = {k: (round(float(v or 0), 2) if k == "revenue" else int(v or 0)) for k, v in dict(row).items()}
    out["avg_check"] = round(out["revenue"] / out["orders"]) if out.get("orders") else 0
    top = db.execute(text("""
        SELECT it->>'title' AS title, sum(coalesce((it->>'qty')::int, 1)) AS qty,
               sum(coalesce((it->>'qty')::int, 1) * coalesce((it->>'price')::float, 0)) AS amount
        FROM orders o, jsonb_array_elements(o.items) it
        WHERE o.user_id = :u AND o.created_at >= :a AND o.created_at < :b AND o.status <> 'cancelled'
        GROUP BY 1 ORDER BY 2 DESC, 3 DESC LIMIT 5
    """), {"u": str(user_id), "a": start, "b": end}).fetchall()
    out["top"] = [{"title": t, "qty": int(q or 0), "amount": round(float(a or 0), 2)} for t, q, a in top]
    return out


# ───────────────────────────── сообщения ─────────────────────────────

_PLACEHOLDER_NAME = re.compile(r"^(клиент|гость|client|\+|\d)", re.IGNORECASE)


def _real_first(name: Optional[str]) -> str:
    """Первое слово, если оно похоже на имя (не «Клиент 0700…», не номер)."""
    try:
        from backend.services.sip_gateway_service import first_name
        return first_name(name)
    except Exception:
        word = " ".join((name or "").split()).split(" ")[0] if name else ""
        return "" if not word or _PLACEHOLDER_NAME.match(word) else word


def _close_names(a: str, b: str) -> bool:
    """Одно имя, по-разному услышанное распознаванием: «Азим» / «Азиз», «Айбек» / «Айбэк» (разница до 2 букв)."""
    a, b = a.lower().replace("э", "е").replace("ё", "е"), b.lower().replace("э", "е").replace("ё", "е")
    if a == b:
        return True
    if abs(len(a) - len(b)) > 2 or min(len(a), len(b)) < 4 or a[0] != b[0]:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] <= (1 if min(len(a), len(b)) <= 4 else 2)


def remember_order_name(contact, client_name: Optional[str]) -> Optional[str]:
    """Имя клиента в заказе — одно на клиента (05.12.2026: в двух звонках речь распознала «Азим» и «Азиз», и клиенту
    пришли сообщения на два разных имени). Карточка без имени получает названное имя; если имя в карточке уже есть,
    а названное отличается на букву-две — это то же имя, в заказ идёт имя карточки. Совсем другое имя (заказ для
    другого человека) остаётся как назвали. Возвращает имя для заказа."""
    named = " ".join(str(client_name or "").split())[:200] or None
    first = _real_first(named)
    if contact is None:
        return named
    card_first = _real_first(contact.name)
    if first and not card_first:
        contact.name = named[:255]
        card_first = first
    if card_first:
        mem = dict(contact.memory) if isinstance(getattr(contact, "memory", None), dict) else {}
        if mem.get("order_name") != card_first:
            mem["order_name"] = card_first
            contact.memory = mem
    if first and card_first and first != card_first and _close_names(first, card_first):
        return " ".join(str(contact.name).split())[:200]
    return named


def client_first_name(o: Order, contact=None) -> str:
    """Как обращаться к клиенту в сообщениях о заказе: имя карточки, иначе имя из заказа."""
    mem = contact.memory if contact is not None and isinstance(getattr(contact, "memory", None), dict) else {}
    return ((_real_first(contact.name) if contact is not None else "") or _real_first(mem.get("order_name"))
            or _real_first(getattr(o, "client_name", None)))


_SERVICE_NOTES = ("Оформлен по согласию клиента", "сверьте с записью")


def _client_note(o: Order) -> str:
    """Пожелания клиента для его же сообщения: только у заказов бота (их пишет бот со слов клиента), без служебных
    пометок вроде «оформлен по согласию клиента в конце звонка»."""
    if getattr(o, "source", None) != "bot" or not getattr(o, "note", None):
        return ""
    parts = [x.strip() for x in str(o.note).split(" · ")]
    parts = [x for x in parts if x and not any(m in x for m in _SERVICE_NOTES)]
    return "; ".join(parts)[:200]


def _receipt_lines(o: Order, cfg: Dict[str, Any], ky: bool) -> List[str]:
    rows = []
    for it in (o.items or [])[:20]:
        qty = int(it.get("qty") or 1)
        var = ", ".join(x for x in (it.get("size"), it.get("color")) if x)
        price = float(it.get("price") or 0)
        rows.append(f"• {it.get('title')}" + (f" ({var})" if var else "") + (f" × {qty}" if qty > 1 else "")
                    + (f": {money(price * qty)}" if price else ""))
    if len(o.items or []) > 20:
        rows.append(f"• … +{len(o.items) - 20}")
    if o.delivery_type != "pickup":
        word = "Жеткирүү" if ky else "Доставка"
        if o.delivery_fee:
            rows.append(f"{word}: {money(o.delivery_fee)}")
        elif str(cfg.get("delivery_note") or "").strip():
            rows.append(f"{word}: {str(cfg['delivery_note']).strip().rstrip('.')}")
        else:
            rows.append(f"{word}: " + ("акысыз" if ky else "бесплатно"))
    if getattr(o, "discount", 0):
        rows.append(("Арзандатуу" if ky else "Скидка") + f": −{money(o.discount)}")
    rows.append(("Жалпы" if ky else "Итого") + f": {money(o.total)}")
    return rows


def _where_when(o: Order, cfg: Dict[str, Any], ky: bool) -> List[str]:
    out = []
    if o.delivery_type == "pickup":
        addr = str(cfg.get("pickup_address") or "").strip()
        out.append("🏠 " + ("Алып кетүү" if ky else "Самовывоз") + (f": {addr}" if addr else ""))
    elif o.address:
        out.append(f"📍 {o.address}")
    if o.delivery_when:
        out.append(f"🕖 {o.delivery_when}")
    return out


def _pay_line(o: Order, cfg: Dict[str, Any], ky: bool, due: bool = False) -> str:
    """Оплата: «Оплачено ✅» / «К оплате: 930 сом наличными курьеру» / способ оплаты."""
    if getattr(o, "paid", False):
        return "💳 " + ("Төлөндү ✅" if ky else "Оплачено ✅")
    how = (PAYMENT_TITLES_KY if ky else PAYMENT_TITLES).get(getattr(o, "payment_method", None) or "", "")
    if due:
        return "💳 " + ("Төлөө керек" if ky else "К оплате") + f": {money(o.total)}" + (f", {how}" if how else "")
    return ("💳 " + ("Төлөм" if ky else "Оплата") + f": {how}") if how else ""


def client_message(o: Order, status: str, cfg: Dict[str, Any], food: bool = False, lang: str = "ru",
                   name: Optional[str] = None, company: str = "") -> str:
    """Текст клиенту о статусе заказа (пишет КОД, не модель: номер, позиции и суммы — без ошибок).

    05.12.2026, владелец: «сообщения об этапах — красиво». Принят — чек столбиком (позиции с ценами, доставка, итог,
    адрес, время, оплата, пожелания); дальше короткие сообщения по этапам: готов (самовывоз), в пути, выдан. Имя —
    одно на клиента (client_first_name), язык — как пишет или говорит клиент (lang «ky» — по-кыргызски)."""
    ky = lang == "ky"
    cfg = cfg or {}
    if name is None:
        name = client_first_name(o, None)
    hi = f"{name}, " if name else ""
    n = f"№ {o.number}"
    if status == "confirmed":
        if ky:
            head = (f"✅ {hi}{n} заказыңыз кабыл алынды" + (" — азыр даярдалып жатат!" if food else "!"))
        else:
            head = (f"✅ {hi}" + (f"заказ {n} принят и уже готовится!" if food else f"заказ {n} подтверждён!"))
        lines = [head[:2] + head[2:3].upper() + head[3:] if not name else head, ""] + _receipt_lines(o, cfg, ky)
        extra = _where_when(o, cfg, ky)
        pay = _pay_line(o, cfg, ky)
        if pay:
            extra.append(pay)
        note = _client_note(o)
        if note:
            extra.append(("📝 Каалоо" if ky else "📝 Пожелания") + f": {note}")
        if extra:
            lines += [""] + extra
        if cfg.get("payment_note") and not getattr(o, "paid", False):
            lines += ["", str(cfg["payment_note"]).strip()]
        return "\n".join(lines).strip()
    if status == "packed" and o.delivery_type == "pickup":
        addr = str(cfg.get("pickup_address") or "").strip()
        if ky:
            lines = [f"🥡 {hi}{n} заказыңыз даяр — алып кетсеңиз болот!"]
        else:
            lines = [f"🥡 {hi}" + ("з" if name else "З") + f"аказ {n} " + ("готов" if food else "собран")
                     + " — можно забирать!"]
        if addr:
            lines.append(f"📍 {addr}")
        pay = _pay_line(o, cfg, ky, due=True)
        if pay:
            lines.append(pay)
        return "\n".join(lines)
    if status == "delivering":
        if ky:
            lines = [f"🛵 {hi}{n} заказыңыз жолдо!"]
            if o.delivery_when:
                lines.append(f"Курьер алып барат: {o.delivery_when}")
        else:
            lines = [f"🛵 {hi}" + ("з" if name else "З") + f"аказ {n} уже в пути!"]
            if o.delivery_when:
                lines.append(f"Курьер привезёт {o.delivery_when}" if o.delivery_when.lower().startswith(("к ", "в ", "через", "до ", "после"))
                             else f"Курьер привезёт: {o.delivery_when}")
        pay = _pay_line(o, cfg, ky, due=True)
        if pay:
            lines.append(pay)
        lines.append("Бир нерсе өзгөрсө — ушул жерге жазыңыз." if ky else "Если что-то изменилось — напишите сюда.")
        return "\n".join(lines)
    if status == "done":
        where = f" «{company}»" if company else ""
        if food:
            return (f"🍽 Аш болсун{', ' + name if name else ''}! {where.strip()} тандаганыңыз үчүн рахмат, дагы күтөбүз 🙏".replace("!  ", "! ")
                    if ky else f"🍽 Приятного аппетита{', ' + name if name else ''}! Спасибо, что выбрали нас{where}. Будем рады видеть снова 🙏")
        return (f"🙏 {hi}сатып алганыңыз үчүн рахмат! Суроо болсо — жазыңыз." if ky
                else f"🙏 {hi}" + ("с" if name else "С") + f"пасибо за покупку{where}! Если будут вопросы — пишите.")
    return ""


def _order_lang(db: Session, o: Order, contact, cfg: Dict[str, Any]) -> str:
    """Язык сообщения: как клиент пишет в мессенджере; заказ со звонка — как он говорил на звонке."""
    mode = str(cfg.get("lang") or "auto")
    if mode in ("ru", "ky"):
        return mode
    if o.channel in ("call", "wa_call"):
        try:
            from backend.models.sip_gateway import SipCall
            from backend.websockets.live_language import is_kyrgyz_speech
            call = order_call(db, o)
            row = db.query(SipCall).filter(SipCall.id == call["id"]).first() if call else None
            turns = [t for t in ((row.transcript if row is not None else None) or [])
                     if isinstance(t, dict) and t.get("role") == "user"]
            if turns:
                ky = sum(1 for t in turns if is_kyrgyz_speech(t.get("text") or ""))
                return "ky" if ky >= max(2, len(turns) // 3) else "ru"
        except Exception as e:
            logger.info(f"[ORDERS] язык по звонку не определён: {e}")
            db.rollback()
    try:
        from backend.services.automations import client_lang
        return client_lang(db, contact.id) if contact is not None else "ru"
    except Exception:
        return "ru"


def _company_name(db: Session, user) -> str:
    try:
        from backend.models.agent_config import AgentConfig
        ag = db.query(AgentConfig).filter(AgentConfig.user_id == user.id).order_by(AgentConfig.created_at.asc()).first()
        name = (getattr(ag, "brand_company_name", None) or "").strip() if ag is not None else ""
        return (name or (getattr(user, "company_name", None) or "")).strip()[:60]
    except Exception:
        return (getattr(user, "company_name", None) or "").strip()[:60]


def _claim_notified(db: Session, order_id, status: str) -> bool:
    """Сообщение о статусе — один раз (атомарно: несколько воркеров, повторные клики)."""
    row = db.execute(text("""
        UPDATE orders SET client_notified = coalesce(client_notified, '[]'::jsonb) || to_jsonb(CAST(:s AS text))
        WHERE id = :id AND NOT (coalesce(client_notified, '[]'::jsonb) ? :s) RETURNING id
    """), {"id": str(order_id), "s": status}).first()
    db.commit()
    return row is not None


async def notify_client_status(owner_id, order_id, status: str) -> bool:
    """Клиенту в его последний мессенджер: принят / готов к выдаче / в пути / выдан. Своя сессия БД."""
    if status not in NOTIFY_ON:
        return False
    from backend.db.session import SessionLocal
    from backend.models.agent_contact import AgentContact
    from backend.models.user import User
    from backend.services.booking_notify import send_to_client
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.id == owner_id).first()
        o = db.query(Order).filter(Order.id == order_id).first()
        if user is None or o is None or o.contact_id is None or o.status != status:
            return False
        cfg = get_settings(db, user.id)
        if not cfg.get("notify_client"):
            return False
        contact = db.query(AgentContact).filter(AgentContact.id == o.contact_id).first()
        if contact is None:
            return False
        msg = client_message(o, status, cfg, is_food(user), lang=_order_lang(db, o, contact, cfg),
                             name=client_first_name(o, contact), company=_company_name(db, user))
        if not msg or not _claim_notified(db, o.id, status):
            return False
        return await send_to_client(db, user, contact, msg)
    except Exception as e:
        db.rollback()
        logger.warning(f"[ORDERS] client notify failed: {e}")
        return False
    finally:
        db.close()


OWNER_ITEMS_MAX = 15


def owner_order_text(o: Order, pay_first: bool = False) -> str:
    """Заказ бота владельцу в Telegram: позиции столбиком с суммой, итог, доставка, оплата (04.12.2026 — раньше
    позиции шли одной строкой «а; б; в и ещё 2», без цен и без способа оплаты)."""
    items = list(o.items or [])
    rows = []
    for it in items[:OWNER_ITEMS_MAX]:
        qty = int(it.get("qty") or 1)
        var = ", ".join(x for x in (it.get("size"), it.get("color")) if x)
        line = f"• {it.get('title')}" + (f" ({var})" if var else "") + (f" × {qty}" if qty > 1 else "")
        price = float(it.get("price") or 0)
        rows.append(line + (f": {money(price * qty)}" if price else ""))
    if len(items) > OWNER_ITEMS_MAX:
        rows.append(f"• и ещё {len(items) - OWNER_ITEMS_MAX}")
    total = f"Итого: {money(o.total)}"
    if o.delivery_fee:
        total += f" (доставка {money(o.delivery_fee)})"
    if o.delivery_type == "pickup":
        how = "Самовывоз"
    else:
        how = "Доставка" + (f": {o.address}" if o.address else "")
    if o.delivery_when:
        how += f", {o.delivery_when}"
    pay = PAYMENT_TITLES.get(o.payment_method or "")
    head = "📞 Заказ со звонка" if (getattr(o, "channel", None) or "") in ("call", "wa_call") else "🛍 Бот оформил заказ"
    lines = [f"**{head} № {o.number}**",
             f"{o.client_name or 'Клиент'}" + (f" · {o.client_phone}" if o.client_phone else ""),
             "", *rows, total, how]
    online_unpaid = (o.payment_method or "") in ("qr", "transfer") and not o.paid
    if pay:
        lines.append(f"Оплата: {pay}" + (" (оплачен)" if o.paid else (" — ждём чек, агент проверит сам" if online_unpaid else "")))
    if o.note:
        lines.append(f"Комментарий: {o.note[:300]}")
    if online_unpaid and pay_first:
        # 05.12.2026, Суши Юми: «сначала оплата, потом заказ уходит» — кухня увидит заказ после проверки чека
        lines += ["", "Кухня увидит заказ после оплаты — придёт сообщение «оплачен по чеку»."]
    else:
        lines += ["", "Подтвердите заказ в кабинете → «Заказы»."]
    return "\n".join(lines)


async def notify_owner_new_order(owner_id, order_id) -> bool:
    """Владельцу в Telegram-бот агента: бот оформил заказ."""
    from backend.db.session import SessionLocal
    from backend.services.owner_notifications import _send
    db = SessionLocal()
    try:
        o = db.query(Order).filter(Order.id == order_id).first()
        agent = _first_agent(db, owner_id)
        if o is None or agent is None:
            return False
        return await _send(agent, db, owner_order_text(o, bool(get_settings(db, owner_id).get("pay_first"))))
    except Exception as e:
        logger.warning(f"[ORDERS] owner notify failed: {e}")
        return False
    finally:
        db.close()


def schedule(coro) -> None:
    try:
        from backend.core.spawn import spawn
        spawn(coro)
    except RuntimeError:
        try:
            from backend.core import background_loop
            background_loop.submit(coro)
        except Exception as e:
            logger.warning(f"[ORDERS] background task skipped: {e}")
