"""
Предоплата салона в одном месте (03.12.2026, салон Анэль: «агент не отправил QR, хотя он есть в каталоге»).

QR для оплаты салон загружает кнопкой «Загрузить QR-код» в «Настройках записи → Правила», рядом с
«Как внести предоплату» и получателем перевода. Файл ложится в библиотеку бота (agent_files, название
«QR для предоплаты»), его id — в booking_pages.settings.prepay_qr_file_id; бот берёт QR оттуда
(booking_tools.prepay_qr_file). Раньше QR искался по слову «QR» в названии файла — картинка из каталога
или «WhatsApp Image.jpeg» не находилась, и клиент QR не получал.

Там же — «Поставить предоплату всем услугам»: сумма предоплаты живёт у услуги, и услуга без неё
(«Маникюр с покрытием») записывалась без предоплаты — ни строки в итоге, ни QR.

ensure_qr_after_run — страховка: после разбора переписки или звонка, в котором появилась запись,
ждущая предоплату, QR уходит клиенту кодом, если агент его не отправил сам.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from backend.services import activity
from backend.services import booking_service as bs

logger = logging.getLogger(__name__)

QR_TITLE = "QR для предоплаты"
QR_MAX_BYTES = 8 * 1024 * 1024
QR_MIMES = ("image/jpeg", "image/png", "image/webp", "image/heic", "image/heif", "application/pdf")
SEND_CHANNELS = ("whatsapp", "telegram", "instagram", "webchat")


class PrepayError(Exception):
    pass


def _agent(db: Session, user_id):
    return bs._first_agent(db, user_id)


def _looks_qr(e) -> bool:
    """Позиция прайса — на самом деле QR для оплаты (салон положил его в «Каталог»), а не услуга."""
    t = (e.title or "").lower()
    return any(w in t for w in ("qr", "кюар", "куар", "кьюар")) and not float(e.price or 0)


def _price_rows(db: Session, user_id) -> List[Any]:
    from backend.models.agent_knowledge import AgentKnowledgeEntry
    return (db.query(AgentKnowledgeEntry)
            .filter(AgentKnowledgeEntry.user_id == user_id, AgentKnowledgeEntry.kind == "product",
                    AgentKnowledgeEntry.is_active.is_(True))
            .all())


def _services(db: Session, user_id) -> List[Any]:
    return [e for e in _price_rows(db, user_id) if not _looks_qr(e)]


def qr_view(db: Session, user_id) -> Optional[Dict[str, Any]]:
    """QR, который бот сейчас отправит клиенту: из «Настроек записи» или найденный по названию файла."""
    from backend.models.agent_file import AgentFile
    from backend.services import agent_media_service
    from backend.services.booking_tools import prepay_qr_file, settings_qr_file
    row = settings_qr_file(db, user_id)
    where = "settings"
    if row is None:
        found = prepay_qr_file(db, user_id)
        if not found:
            return None
        row = db.query(AgentFile).filter(AgentFile.id == found["file_id"]).first()
        where = "files"
        if row is None:
            return None
    try:
        url = agent_media_service.file_link(row, expires_seconds=3600)
    except Exception:
        url = None
    return {"file_id": str(row.id), "title": row.title or row.filename, "filename": row.filename,
            "kind": row.kind, "url": url, "where": where}


def status(db: Session, user) -> Dict[str, Any]:
    rows = _services(db, user.id)
    with_prepay = [e for e in rows if bs.clean_prepay(getattr(e, "prepay", None))]
    fixed = [bs.clean_prepay(e.prepay)["value"] for e in with_prepay if bs.clean_prepay(e.prepay)["type"] == "fixed"]
    common = max(set(fixed), key=fixed.count) if fixed else None
    return {"qr": qr_view(db, user.id), "has_agent": _agent(db, user.id) is not None,
            "services_total": len(rows), "services_with_prepay": len(with_prepay),
            "common_amount": common,
            "without_prepay": [e.title for e in rows if e not in with_prepay][:12],
            # QR, положенный в «Каталог», — в прайсе как услуга: бот может предложить его клиенту
            "qr_in_price": [{"id": str(e.id), "title": e.title} for e in _price_rows(db, user.id) if _looks_qr(e)]}


async def upload_qr(db: Session, user, data: bytes, filename: str, mime: Optional[str]) -> Dict[str, Any]:
    from backend.services import agent_media_service
    from backend.services.r2_storage import R2StorageService
    if not data:
        raise PrepayError("Файл пустой")
    if len(data) > QR_MAX_BYTES:
        raise PrepayError("Файл больше 8 МБ — пришлите картинку поменьше")
    mime = agent_media_service.guess_mime(filename or "qr.jpg", mime)
    if mime not in QR_MIMES and not (mime or "").startswith("image/"):
        raise PrepayError("Нужна картинка с QR-кодом (JPG, PNG) или PDF")
    agent = _agent(db, user.id)
    if agent is None:
        raise PrepayError("Сначала создайте бота — QR отправляет он")
    if not R2StorageService.objects_available():
        raise PrepayError("Хранилище файлов не настроено — напишите в поддержку")
    row = await agent_media_service.store_file(
        db, user_id=user.id, agent_config_id=agent.id, data=data, filename=filename or "qr.jpg", mime=mime,
        source="library", title=QR_TITLE,
        description="QR для предоплаты записи. Бот отправляет его клиенту сам после записи.", status="ready")
    if not row.storage_key:
        db.delete(row)
        db.commit()
        raise PrepayError("Не получилось сохранить файл — попробуйте ещё раз")
    page = bs.get_page(db, user)
    old_id = bs.settings_of(page).get("prepay_qr_file_id")
    page.settings = dict(page.settings or {}, prepay_qr_file_id=str(row.id))
    activity.log(db, user.id, "settings.update", "settings",
                 "QR для предоплаты: " + ("заменён" if old_id else "загружен"), user=user)
    db.commit()
    if old_id and old_id != str(row.id):
        await _drop_file(db, user.id, old_id)
    return status(db, user)


async def remove_qr(db: Session, user) -> Dict[str, Any]:
    page = bs.get_page(db, user, create=False)
    old_id = bs.settings_of(page).get("prepay_qr_file_id") if page is not None else ""
    if page is not None and old_id:
        page.settings = dict(page.settings or {}, prepay_qr_file_id="")
        activity.log(db, user.id, "settings.update", "settings", "QR для предоплаты: убран", user=user)
        db.commit()
        await _drop_file(db, user.id, old_id)
    return status(db, user)


async def _drop_file(db: Session, user_id, file_id: str) -> None:
    from backend.models.agent_file import AgentFile
    from backend.services import agent_media_service
    try:
        row = db.query(AgentFile).filter(AgentFile.id == file_id, AgentFile.user_id == user_id,
                                         AgentFile.title == QR_TITLE).first()
        if row is not None:
            await agent_media_service.delete_file(db, row)
    except Exception as e:
        db.rollback()
        logger.warning(f"[PREPAY] старый QR не удалён: {e}")


def set_all_services(db: Session, user, value) -> Dict[str, Any]:
    """Одна сумма предоплаты всем услугам прайса (0 — убрать предоплату у всех)."""
    try:
        v = float(str(value).replace(" ", "").replace(",", "."))
    except (TypeError, ValueError):
        raise PrepayError("Введите сумму цифрами, например 300")
    if v < 0 or v > 1_000_000:
        raise PrepayError("Сумма предоплаты — от 0 до 1 000 000 сом")
    rule = {"type": "fixed", "value": round(v, 2)} if v > 0 else None
    rows = _services(db, user.id)
    changed = 0
    for e in rows:
        if bs.clean_prepay(getattr(e, "prepay", None)) != rule:
            e.prepay = rule
            changed += 1
    if changed:
        activity.log(db, user.id, "service.update", "service",
                     (f"Предоплата {bs._num(v)} сом всем услугам" if rule else "Предоплата убрана у всех услуг")
                     + f" · изменено услуг: {changed}", user=user)
    db.commit()
    return dict(status(db, user), changed=changed)


# ───────────────────────── страховка: QR после записи ─────────────────────────

def _naive(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def qr_sent_since(db: Session, contact_id, file_id: str, since: datetime) -> bool:
    """Этот QR уже уходил клиенту после `since` (любой мессенджер)."""
    from backend.models.agent_instagram import AgentInstagramMessage
    from backend.models.agent_telegram_account import AgentTelegramMessage
    from backend.models.agent_whatsapp import AgentWhatsAppMessage
    from backend.models.webchat import AgentWebChatMessage
    since = _naive(since)
    for model in (AgentWhatsAppMessage, AgentTelegramMessage, AgentInstagramMessage, AgentWebChatMessage):
        row = (db.query(model.id).filter(model.agent_contact_id == contact_id, model.attachment_id == file_id,
                                         model.created_at >= since).first())
        if row is not None:
            return True
    return False


def due_bookings(db: Session, user_id, contact_id) -> List[Any]:
    from backend.models.booking import Booking
    return (db.query(Booking)
            .filter(Booking.user_id == user_id, Booking.contact_id == contact_id,
                    Booking.status.in_(("booked", "confirmed")), Booking.prepaid_at.is_(None),
                    Booking.prepay_amount > 0, Booking.start_at > bs.now_utc())
            .order_by(Booking.start_at).all())


def caption(amount: float, lang: str = "ru") -> str:
    if lang == "ky":
        return f"Алдын ала төлөм {bs._num(amount)} сом, QR-код аркылуу 🙏 Төлөгөндөн кийин чекти жөнөтүп коюңуз."
    return f"Предоплата {bs._num(amount)} сом по QR-коду 🙏 После оплаты пришлите, пожалуйста, чек."


async def ensure_qr_after_run(agent_call_id, call_direction: str, since: datetime) -> Optional[Dict[str, Any]]:
    """После разбора: запись клиента, созданная или изменённая в этом разборе (у звонка — за время звонка),
    ждёт предоплату, а QR после её создания клиенту не уходил → отправить QR с короткой подписью.
    Своя сессия БД, ошибки не бросает."""
    from backend.db.session import SessionLocal
    db = SessionLocal()
    try:
        return await _ensure(db, agent_call_id, call_direction, since)
    except Exception as e:
        db.rollback()
        logger.warning(f"[PREPAY] QR после разбора {agent_call_id} не отправлен: {e}")
        return None
    finally:
        db.close()


async def _ensure(db: Session, agent_call_id, call_direction: str, since: datetime) -> Optional[Dict[str, Any]]:
    from backend.models.agent_call import AgentCall
    from backend.models.agent_config import AgentConfig
    from backend.models.agent_contact import AgentContact
    from backend.services import agent_pause
    from backend.services.booking_tools import prepay_qr_file
    call = db.query(AgentCall).filter(AgentCall.id == agent_call_id).first()
    if call is None or not call.agent_contact_id:
        return None
    contact = db.query(AgentContact).filter(AgentContact.id == call.agent_contact_id).first()
    if contact is None:
        return None
    due = due_bookings(db, contact.user_id, contact.id)
    since_n = _naive(since)
    fresh = [b for b in due if _naive(b.created_at) >= since_n or _naive(b.updated_at) >= since_n]
    if not fresh:
        return None
    qr = prepay_qr_file(db, contact.user_id)
    if not qr:
        return None
    first_created = min(_naive(b.created_at) for b in fresh)
    if qr_sent_since(db, contact.id, qr["file_id"], min(first_created, since_n)):
        return None
    if agent_pause.is_paused(contact):
        return None
    mem = contact.memory or {}
    if mem.get("no_messages_at") or mem.get("wrong_number_at"):
        return None
    agent = db.query(AgentConfig).filter(AgentConfig.id == contact.agent_config_id).first()
    if agent is None:
        return None
    direction = (call_direction or "").lower()
    channel = direction.split("_")[0] if direction.split("_")[0] in SEND_CHANNELS else None
    if channel is None:
        from backend.services.agent_tools import _detect_recent_channel
        channel = _detect_recent_channel(db, agent.id, contact.id) or "whatsapp"
    start = bs._aw(fresh[0].start_at)
    amount = sum(float(b.prepay_amount or 0) for b in due if bs._aw(b.start_at) == start)
    try:
        from backend.services.automations import client_lang
        lang = client_lang(db, contact.id)
    except Exception:
        db.rollback()
        lang = "ru"
    from backend.services import agent_tools as at
    from backend.services import webchat_service
    send = {"whatsapp": at.fn_whatsapp_send_file, "telegram": at.fn_telegram_send_file,
            "instagram": at.fn_instagram_send_file, "webchat": webchat_service.fn_webchat_send_file}[channel]
    kw = {} if channel == "webchat" else {"skip_rate_limit": True}
    res = await send({"agent_contact_id": str(contact.id), "file_id": qr["file_id"], "caption": caption(amount, lang)},
                     str(contact.user_id), agent, db, **kw)
    logger.info(f"[PREPAY] QR после записи → {contact.id} ({channel}): {res.get('ok')} {res.get('error') or ''}")
    return res
