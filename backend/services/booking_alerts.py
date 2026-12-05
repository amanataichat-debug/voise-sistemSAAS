"""
Уведомления о записях на телефон (Web Push) — мастеру, администраторам и владельцу (01.12.2026).

Мастер ждёт на телефоне: «К вам новая запись: 15:00 Тайский массаж». Записи появляются из многих мест
(администратор в журнале, бот в переписке, голосовой агент, клиент по ссылке, «Мои записи», лист ожидания,
сам мастер в своём кабинете), поэтому уведомления не вызываются в каждом из них, а ловятся один раз —
событиями сессии SQLAlchemy:

  * after_flush  — новые записи (Booking в session.new) и записи, ставшие «отменена», копятся в session.info;
  * after_commit — набранное уходит в фоновый поток (ThreadPoolExecutor на 2 потока), который заново читает
    записи из базы. Запись, откатанная вместе с транзакцией (пробная запись бота в два шага — savepoint),
    в базе не найдётся — уведомления не будет;
  * after_rollback — копилка очищается.

Кому:
  * мастеру записи (вход сотрудника, привязанный к мастеру — booking_resources.team_member_id): новая к нему
    и отмена его записи. Телефон клиента в уведомлении мастера не пишется (как и в его кабинете);
  * администраторам — включённым сотрудникам с разделом «Онлайн-запись» (booking): новая запись;
  * владельцу — новая запись не им самим (бот, звонок, ссылка, сотрудник).
Того, кто сам создал запись (владелец или сотрудник — db.info["actor"], ставит get_current_user), не будим.

Push уходит только на телефоны, где человек включил уведомления (кнопка «Уведомления» в кабинете мастера,
«Получать уведомления» у владельца). Выключатель — BOOKING_PUSH=0.
"""

from __future__ import annotations

import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import event
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

ENABLED = (os.getenv("BOOKING_PUSH", "1") or "1").strip().lower() not in ("0", "false", "no", "off")
_KEY = "voksy_booking_alerts"
_OKEY = "voksy_order_alerts"
_POOL: Optional[ThreadPoolExecutor] = None
_POOL_LOCK = threading.Lock()
_INSTALLED = False
SENDER = None          # тесты подменяют: SENDER(owner_id, member_id|None, title, body, url, tag) → int

SOURCE_TITLES = {"bot": "бот", "call": "звонок", "online": "по ссылке", "cabinet": "«Мои записи»",
                 "waitlist": "лист ожидания", "staff": "администратор", "owner": "владелец"}


def _pool() -> ThreadPoolExecutor:
    global _POOL
    with _POOL_LOCK:
        if _POOL is None:
            _POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="booking-push")
        return _POOL


# ───────────────────────────── сбор в сессии ─────────────────────────────

def _after_flush(session: Session, flush_context) -> None:
    _collect_orders(session)
    try:
        from backend.models.booking import Booking
    except Exception:
        return
    box = None
    for obj in list(session.new):
        if isinstance(obj, Booking) and obj.id:
            box = box if box is not None else session.info.setdefault(_KEY, {})
            box[str(obj.id)] = "new"
    for obj in list(session.dirty):
        if isinstance(obj, Booking) and obj.id and obj.status == "cancelled":
            try:
                from sqlalchemy import inspect
                hist = inspect(obj).attrs.status.history
            except Exception:
                continue
            if hist.has_changes() and "cancelled" in (hist.added or ()) and "cancelled" not in (hist.deleted or ()):
                box = box if box is not None else session.info.setdefault(_KEY, {})
                if box.get(str(obj.id)) != "new":
                    box[str(obj.id)] = "cancelled"


def _collect_orders(session: Session) -> None:
    """Новые заказы (05.12.2026: «кухня видит заказ сразу») — копятся до commit, как записи."""
    try:
        from backend.models.order import Order
    except Exception:
        return
    for obj in list(session.new):
        if isinstance(obj, Order) and obj.id:
            session.info.setdefault(_OKEY, set()).add(str(obj.id))


def _after_commit(session: Session) -> None:
    orders = session.info.pop(_OKEY, None)
    box = session.info.pop(_KEY, None)
    actor = session.info.get("actor")
    if orders:
        try:
            _pool().submit(_dispatch_orders_safe, set(orders), actor)
        except Exception as e:
            logger.warning(f"[ORDER-PUSH] submit failed: {e}")
    if not box:
        return
    try:
        _pool().submit(_dispatch_safe, dict(box), actor)
    except Exception as e:
        logger.warning(f"[BOOKING-PUSH] submit failed: {e}")


def _after_rollback(session: Session) -> None:
    session.info.pop(_KEY, None)
    session.info.pop(_OKEY, None)


def install() -> None:
    """Подключить события один раз на процесс (app.py и тесты)."""
    global _INSTALLED
    if _INSTALLED or not ENABLED:
        return
    event.listen(Session, "after_flush", _after_flush)
    event.listen(Session, "after_commit", _after_commit)
    event.listen(Session, "after_rollback", _after_rollback)
    _INSTALLED = True


# ───────────────────────────── отправка ─────────────────────────────

def _send(owner_id, member_id, title: str, body: str, url: str, tag: str) -> int:
    if SENDER is not None:
        return int(SENDER(owner_id, member_id, title, body, url, tag) or 0)
    from backend.db.session import SessionLocal
    from backend.services import push_service
    db = SessionLocal()
    try:
        return push_service.send_to_user_sync(db, owner_id, title, body, url, tag, member_id=member_id)
    finally:
        db.close()


def _dispatch_safe(box: Dict[str, str], actor) -> None:
    try:
        dispatch(box, actor)
    except Exception as e:
        logger.warning(f"[BOOKING-PUSH] dispatch failed: {e}")


def _when(b) -> str:
    from backend.services import booking_service as bs
    try:
        return bs.fmt_local(b.start_at)
    except Exception:
        return b.start_at.strftime("%d.%m %H:%M")


def plan(db: Session, box: Dict[str, str], actor=None) -> List[Tuple[Any, Optional[str], str, str, str, str]]:
    """Что кому отправить: [(owner_id, member_id|None, заголовок, текст, ссылка, tag)]. Читает записи заново:
    откатанных нет — уведомлений о них тоже."""
    from backend.models.booking import Booking, BookingResource
    from backend.models.team import TeamMember
    from backend.services.team_service import clean_permissions
    ids = []
    for k in box:
        try:
            ids.append(uuid.UUID(k))
        except (ValueError, TypeError):
            continue
    if not ids:
        return []
    rows = db.query(Booking).filter(Booking.id.in_(ids)).all()
    if not rows:
        return []
    actor_kind, actor_id = (actor or (None, None))
    out = []
    # визит из нескольких услуг — одно уведомление на визит (по первой услуге)
    seen_visits = set()
    by_owner: Dict[str, List[Any]] = {}
    for b in sorted(rows, key=lambda x: x.start_at):
        vkey = (str(b.visit_id) if b.visit_id else str(b.id), box.get(str(b.id)))
        if vkey in seen_visits:
            continue
        seen_visits.add(vkey)
        by_owner.setdefault(str(b.user_id), []).append(b)
    for owner_id, items in by_owner.items():
        staff = db.query(TeamMember).filter(TeamMember.owner_id == items[0].user_id, TeamMember.is_active.is_(True)).all()
        admins = [m for m in staff if "booking" in clean_permissions(m.permissions)]
        res_ids = {b.resource_id for b in items if b.resource_id}
        resources = {r.id: r for r in db.query(BookingResource).filter(BookingResource.id.in_(res_ids)).all()} if res_ids else {}
        active_ids = {m.id for m in staff}
        for b in items:
            kind = box.get(str(b.id))
            if kind == "new" and b.status == "cancelled":
                continue
            r = resources.get(b.resource_id)
            when = _when(b)
            what = b.service_title or "запись"
            client = (b.client_name or "Клиент").strip()
            master_member = r.team_member_id if (r is not None and r.team_member_id in active_ids) else None
            day = b.start_at.date().isoformat()
            if master_member and not (actor_kind == "staff" and str(actor_id) == str(master_member)):
                if kind == "new":
                    out.append((b.user_id, str(master_member), f"Новая запись к вам · {when}",
                                f"{what} — {client}", "/static/master.html", f"bk-{b.id}"))
                elif kind == "cancelled":
                    out.append((b.user_id, str(master_member), f"Запись отменена · {when}",
                                f"{what} — {client}", "/static/master.html", f"bk-{b.id}"))
            if kind != "new":
                continue
            by_master = master_member is not None and actor_kind == "staff" and str(actor_id) == str(master_member)
            src = "записал сам мастер" if by_master else SOURCE_TITLES.get(b.source or "", "")
            body = f"{what} — {client}" + (f" · к {r.name}" if r is not None else "") + (f" · {src}" if src else "")
            url = f"/static/booking.html?open={b.id}&date={day}"
            for m in admins:
                if m.id == master_member or (actor_kind == "staff" and str(actor_id) == str(m.id)):
                    continue
                out.append((b.user_id, str(m.id), f"Новая запись · {when}", body, url, f"bk-{b.id}"))
            if actor_kind != "owner":
                out.append((b.user_id, None, f"Новая запись · {when}", body, url, f"bk-{b.id}"))
    return out


def dispatch(box: Dict[str, str], actor=None) -> int:
    from backend.db.session import SessionLocal
    db = SessionLocal()
    try:
        items = plan(db, box, actor)
    finally:
        db.close()
    sent = 0
    for owner_id, member_id, title, body, url, tag in items:
        try:
            sent += _send(owner_id, member_id, title, body, url, tag)
        except Exception as e:
            logger.warning(f"[BOOKING-PUSH] send failed: {e}")
    if sent:
        logger.info(f"[BOOKING-PUSH] {sent} уведомл. о записях ({len(box)} зап.)")
    return sent


# ───────────────────────────── новые заказы ─────────────────────────────

ORDER_SOURCES = {"bot": "оформил бот", "staff": "", "owner": ""}


def plan_orders(db: Session, ids, actor=None) -> List[Tuple[Any, Optional[str], str, str, str, str]]:
    """Новый заказ → сотрудникам с разделом «Заказы» (кухня, курьер, продавец) и владельцу, кроме того, кто его
    оформил. Заказ, откатанный вместе с транзакцией, в базе не найдётся — уведомления не будет."""
    from backend.models.order import Order
    from backend.models.team import TeamMember
    from backend.services import order_service as osvc
    from backend.services.team_service import clean_permissions
    keys = []
    for k in ids or ():
        try:
            keys.append(uuid.UUID(str(k)))
        except (ValueError, TypeError):
            continue
    if not keys:
        return []
    rows = db.query(Order).filter(Order.id.in_(keys)).all()
    actor_kind, actor_id = (actor or (None, None))
    out = []
    staff_cache: Dict[str, List[Any]] = {}
    from backend.services.order_payment import needs_payment
    pay_first: Dict[str, bool] = {}
    for o in sorted(rows, key=lambda x: x.number or 0):
        if o.status == "cancelled":
            continue
        key = str(o.user_id)
        if key not in pay_first:
            pay_first[key] = bool(osvc.get_settings(db, o.user_id).get("pay_first"))
        if pay_first[key] and needs_payment(o):
            continue    # «кухня готовит после оплаты»: уведомим, когда агент проверит чек (order_payment._push_paid)
        if key not in staff_cache:
            members = db.query(TeamMember).filter(TeamMember.owner_id == o.user_id, TeamMember.is_active.is_(True)).all()
            staff_cache[key] = [m for m in members if "orders" in clean_permissions(m.permissions)]
        how = "самовывоз" if o.delivery_type == "pickup" else "доставка"
        if o.delivery_when:
            how += f" {o.delivery_when}"
        src = ORDER_SOURCES.get(o.source or "", "") or (o.created_by or "")
        title = f"Новый заказ № {o.number} · {osvc.money(o.total)}"
        body = osvc.items_text(o.items or [], limit=5) + f" · {how}" + (f" · {src}" if src else "")
        if o.note:
            body += f" · {str(o.note).split(' · ')[0][:80]}"
        url = f"/static/orders.html?order={o.id}"
        for m in staff_cache[key]:
            if actor_kind == "staff" and str(actor_id) == str(m.id):
                continue
            out.append((o.user_id, str(m.id), title, body, url, f"od-{o.id}"))
        if actor_kind != "owner":
            out.append((o.user_id, None, title, body, url, f"od-{o.id}"))
    return out


def _dispatch_orders_safe(ids, actor) -> None:
    try:
        from backend.db.session import SessionLocal
        db = SessionLocal()
        try:
            items = plan_orders(db, ids, actor)
        finally:
            db.close()
        sent = 0
        for owner_id, member_id, title, body, url, tag in items:
            try:
                sent += _send(owner_id, member_id, title, body, url, tag)
            except Exception as e:
                logger.warning(f"[ORDER-PUSH] send failed: {e}")
        if sent:
            logger.info(f"[ORDER-PUSH] {sent} уведомл. о новых заказах")
    except Exception as e:
        logger.warning(f"[ORDER-PUSH] dispatch failed: {e}")
