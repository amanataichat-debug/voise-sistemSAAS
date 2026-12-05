"""
Оплата заказа по QR и проверка чека (05.12.2026, суши-доставка «Суши Юми»: «агент отправляет QR на оплату,
проверяет чек, потом заказ идёт на кухню и в доставку»).

Где владелец задаёт реквизиты — «Заказы → ⚙ Настройки → Оплата по QR»:
  * «Загрузить QR-код» — картинка (JPG, PNG) или PDF. Файл ложится в библиотеку бота (agent_files, название
    «QR для оплаты заказа»), его id — в order_settings.data.pay_qr_file_id (обычный PUT настроек его не меняет);
  * «Получатель перевода» — имя, как в банке («Айгерим Т.»), и номер, на который приходят переводы: по ним КОД
    сверяет чек (имя или номер — хватит одного; номер в чеке бывает частично скрыт звёздочками);
  * «Кухня готовит после оплаты» (pay_first) — заказ с оплатой по QR или переводом, пока не оплачен, стоит на
    «Кухне» в колонке «Ждут оплату» без кнопки «Принять».
Своего QR нет — берётся QR предоплаты из «Настроек записи» или картинка из файлов бота со словом «QR / оплат»
в названии; получатель — тоже из «Настроек записи» (booking_tools.prepay_qr_file, prepay_recipient_*).

Агент (order_tools): create_order с payment_method qr|transfer отдаёт блок pay (сумма, file_id QR, подпись) —
агент шлёт QR файлом. Клиент прислал чек → check_order_receipt: сверка кодом (prepay_receipt.check_text:
получатель, сумма не меньше суммы заказа, дата не старше 3 дней; плюс чек не использован для другого заказа или
записи) → заказ «оплачен» (paid, paid_at, payment_info), владельцу — Telegram, сотрудникам с разделом
«Заказы» при pay_first — push «оплачен, можно готовить». Не сошлось → причины модели и Telegram владельцу.
ensure_qr_after_run — страховка после разбора переписки или звонка: заказ ждёт оплату по QR, а QR после его
оформления клиенту не уходил → QR уходит кодом.
"""

from __future__ import annotations

import json
import logging
import uuid as _uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from backend.services import order_service as osvc

logger = logging.getLogger(__name__)

QR_TITLE = "QR для оплаты заказа"
QR_MAX_BYTES = 8 * 1024 * 1024
QR_MIMES = ("image/jpeg", "image/png", "image/webp", "image/heic", "image/heif", "application/pdf")
ONLINE_METHODS = ("qr", "transfer")
RECEIPT_ORDER_DAYS = 3          # чек относится к заказу не старше 3 дней
SEND_CHANNELS = ("whatsapp", "telegram", "instagram", "webchat")


class PaymentError(Exception):
    pass


TOOL = {
    "type": "function",
    "name": "check_order_receipt",
    "description": (
        "Заказы: проверить чек оплаты заказа, который прислал клиент (скриншот или PDF перевода по QR). "
        "Вызывай, как только клиент прислал чек после заказа: file_id — из строки вложения [file_id=…]. "
        "Код сам сверит получателя, сумму заказа, дату и что этот чек не присылали раньше. "
        "ok=true — заказ оплачен: поблагодари клиента одним сообщением, как сказано в next. "
        "ok=false — мягко скажи клиенту, что именно не сходится (problems), и попроси верный чек; "
        "клиент настаивает, что всё верно, — передай администратору (notify_owner_handoff)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_id": {"type": "string", "description": "id вложения с чеком из [file_id=…]"},
            "order_number": {"type": "string", "description": "Номер заказа (1024). Пусто — последний неоплаченный заказ клиента"},
        },
        "required": ["file_id"],
    },
}


def _dump(d: Dict[str, Any]) -> str:
    return json.dumps(d, ensure_ascii=False, default=str)


# ───────────────────────────── реквизиты ─────────────────────────────

def _settings_qr_row(db: Session, user_id):
    from backend.models.agent_file import AgentFile
    fid = str(osvc.get_settings(db, user_id).get("pay_qr_file_id") or "")
    if not fid:
        return None
    try:
        return (db.query(AgentFile).filter(AgentFile.id == _uuid.UUID(fid), AgentFile.user_id == user_id,
                                           AgentFile.storage_key.isnot(None)).first())
    except (ValueError, TypeError):
        return None
    except Exception:
        db.rollback()
        return None


def qr_file(db: Session, user_id) -> Optional[Dict[str, Any]]:
    """QR, который бот отправит клиенту: из «Заказы → Настройки», иначе QR предоплаты записи / из файлов бота."""
    row = _settings_qr_row(db, user_id)
    if row is not None:
        return {"file_id": str(row.id), "title": row.title or row.filename, "where": "orders"}
    try:
        from backend.services.booking_tools import prepay_qr_file
        found = prepay_qr_file(db, user_id)
    except Exception:
        db.rollback()
        found = None
    return dict(found, where="other") if found else None


def recipient(db: Session, user_id) -> Tuple[str, str]:
    """Получатель перевода: «Заказы → Настройки», иначе «Настройки записи» (тот же счёт у салона и кафе)."""
    cfg = osvc.get_settings(db, user_id)
    name = str(cfg.get("pay_recipient_name") or "").strip()
    phone = str(cfg.get("pay_recipient_phone") or "").strip()
    if name or phone:
        return name, phone
    try:
        from backend.models.booking import BookingPage
        from backend.services import booking_service as bs
        page = db.query(BookingPage).filter(BookingPage.user_id == user_id).first()
        if page is not None:
            b = bs.settings_of(page)
            return str(b.get("prepay_recipient_name") or "").strip(), str(b.get("prepay_recipient_phone") or "").strip()
    except Exception:
        db.rollback()
    return "", ""


def qr_view(db: Session, user_id) -> Optional[Dict[str, Any]]:
    from backend.models.agent_file import AgentFile
    from backend.services import agent_media_service
    q = qr_file(db, user_id)
    if not q:
        return None
    row = db.query(AgentFile).filter(AgentFile.id == q["file_id"]).first()
    if row is None:
        return None
    try:
        url = agent_media_service.file_link(row, expires_seconds=3600)
    except Exception:
        url = None
    return {"file_id": str(row.id), "title": row.title or row.filename, "kind": row.kind, "url": url,
            "where": q["where"]}


def public_settings(db: Session, user_id) -> Dict[str, Any]:
    """Настройки заказов для окна «Настройки»: + QR (с картинкой) и откуда взят получатель."""
    out = osvc.get_settings(db, user_id)
    out["qr"] = qr_view(db, user_id)
    if not (out.get("pay_recipient_name") or out.get("pay_recipient_phone")):
        name, phone = recipient(db, user_id)
        if name or phone:
            out["recipient_from_booking"] = {"name": name, "phone": phone}
    return out


def _agent(db: Session, user_id):
    from backend.models.agent_config import AgentConfig
    return (db.query(AgentConfig).filter(AgentConfig.user_id == user_id)
            .order_by(AgentConfig.created_at).first())


async def upload_qr(db: Session, user, data: bytes, filename: str, mime: Optional[str]) -> Dict[str, Any]:
    from backend.services import agent_media_service
    from backend.services.r2_storage import R2StorageService
    if not data:
        raise PaymentError("Файл пустой")
    if len(data) > QR_MAX_BYTES:
        raise PaymentError("Файл больше 8 МБ — пришлите картинку поменьше")
    mime = agent_media_service.guess_mime(filename or "qr.jpg", mime)
    if mime not in QR_MIMES and not (mime or "").startswith("image/"):
        raise PaymentError("Нужна картинка с QR-кодом (JPG, PNG) или PDF")
    agent = _agent(db, user.id)
    if agent is None:
        raise PaymentError("Сначала создайте бота — QR клиенту отправляет он")
    if not R2StorageService.objects_available():
        raise PaymentError("Хранилище файлов не настроено — напишите в поддержку")
    row = await agent_media_service.store_file(
        db, user_id=user.id, agent_config_id=agent.id, data=data, filename=filename or "qr.jpg", mime=mime,
        source="library", title=QR_TITLE,
        description="QR для оплаты заказа. Бот отправляет его клиенту сам после оформления заказа с оплатой по QR.",
        status="ready")
    if not row.storage_key:
        db.delete(row)
        db.commit()
        raise PaymentError("Не получилось сохранить файл — попробуйте ещё раз")
    old_id = str(osvc.get_settings(db, user.id).get("pay_qr_file_id") or "")
    osvc.save_settings(db, user.id, {"pay_qr_file_id": str(row.id)}, internal=True)
    db.commit()
    if old_id and old_id != str(row.id):
        await _drop_file(db, user.id, old_id)
    return public_settings(db, user.id)


async def remove_qr(db: Session, user) -> Dict[str, Any]:
    old_id = str(osvc.get_settings(db, user.id).get("pay_qr_file_id") or "")
    if old_id:
        osvc.save_settings(db, user.id, {"pay_qr_file_id": ""}, internal=True)
        db.commit()
        await _drop_file(db, user.id, old_id)
    return public_settings(db, user.id)


async def _drop_file(db: Session, user_id, file_id: str) -> None:
    from backend.models.agent_file import AgentFile
    from backend.services import agent_media_service
    try:
        row = db.query(AgentFile).filter(AgentFile.id == _uuid.UUID(file_id), AgentFile.user_id == user_id,
                                         AgentFile.title == QR_TITLE).first()
        if row is not None:
            await agent_media_service.delete_file(db, row)
    except Exception as e:
        db.rollback()
        logger.warning(f"[ORDER-PAY] старый QR не удалён: {e}")


# ───────────────────────────── QR клиенту ─────────────────────────────

def needs_payment(o) -> bool:
    """Заказ ждёт оплату переводом: способ QR / перевод, не оплачен, не выдан и не отменён."""
    return ((getattr(o, "payment_method", None) or "") in ONLINE_METHODS and not getattr(o, "paid", False)
            and getattr(o, "status", "") not in ("done", "cancelled"))


def caption(o, lang: str = "ru", pay_first: bool = False, food: bool = False) -> str:
    """Подпись к QR. pay_first — «сначала оплата, потом заказ уходит» (Суши Юми): говорим, что будет после чека."""
    total = osvc.money(o.total)
    if lang == "ky":
        if pay_first:
            where = "ашканага" if food else "иштетүүгө"
            return (f"№ {o.number} заказдын төлөмү: {total}, QR-код аркылуу 🙏 Төлөгөндөн кийин чекти жөнөтүңүз — "
                    f"заказды дароо {where} беребиз.")
        return f"№ {o.number} заказдын төлөмү: {total}, QR-код аркылуу 🙏 Төлөгөндөн кийин чекти жөнөтүп коюңуз."
    if pay_first:
        where = "на кухню" if food else "в работу"
        return (f"Оплата заказа № {o.number}: {total} по QR-коду 🙏 Пришлите, пожалуйста, чек после оплаты — "
                f"и сразу передадим заказ {where}.")
    return f"Оплата заказа № {o.number}: {total} по QR-коду 🙏 После оплаты пришлите, пожалуйста, чек."


def _caption_for(db: Session, user_id, o, lang: str) -> str:
    from backend.models.user import User
    user = db.query(User).filter(User.id == user_id).first()
    return caption(o, lang, pay_first=bool(osvc.get_settings(db, user_id).get("pay_first")), food=osvc.is_food(user))


def pay_block(db: Session, user_id, o, lang: str = "ru") -> Optional[Dict[str, Any]]:
    """Что агент делает с оплатой сразу после create_order (и в list_orders у неоплаченного заказа)."""
    if not needs_payment(o):
        return None
    pay_first = bool(osvc.get_settings(db, user_id).get("pay_first"))
    out: Dict[str, Any] = {"amount": o.total, "caption": _caption_for(db, user_id, o, lang)}
    if pay_first:
        out["waits_payment"] = ("Заказ уйдёт на кухню и в доставку только после оплаты — не пиши клиенту, что заказ "
                                "принят или передан, пока check_order_receipt не ответит ok")
    qr = qr_file(db, user_id)
    if qr:
        out["qr_file_id"] = qr["file_id"]
        out["next"] = ("Сразу отправь клиенту QR файлом (whatsapp_send_file / telegram_send_file / instagram_send_file: "
                       "file_id = pay.qr_file_id, caption = pay.caption) — подпись и есть сообщение об оплате, отдельный "
                       "текст про оплату не нужен. Клиент пришлёт чек — check_order_receipt(file_id чека).")
        return out
    how = str(osvc.get_settings(db, user_id).get("payment_note") or "").strip()
    if how:
        out["how"] = how
        out["next"] = ("QR-кода в настройках нет: одним сообщением напиши, как оплатить (pay.how), сумму и попроси "
                       "прислать чек. Чек — check_order_receipt(file_id чека).")
    else:
        out["next"] = ("Реквизитов для оплаты в настройках нет: скажи клиенту, что реквизиты пришлёт администратор, "
                       "и передай владельцу (notify_owner_handoff).")
    return out


# ───────────────────────────── проверка чека ─────────────────────────────

def _contact(db: Session, user_id, cid):
    from backend.models.agent_contact import AgentContact
    try:
        return (db.query(AgentContact).filter(AgentContact.id == _uuid.UUID(str(cid)),
                                              AgentContact.user_id == user_id).first()) if cid else None
    except (ValueError, TypeError):
        return None


def _same_client(o, contact) -> bool:
    if contact is None:
        return True
    if str(o.contact_id or "") == str(contact.id):
        return True
    a, b = osvc._digits9(o.client_phone), osvc._digits9(contact.phone)
    return bool(a and a == b)


def _order_for(db: Session, user, args: Dict[str, Any], context: Dict[str, Any]):
    """Заказ этого чека: названный (в переписке — только своего клиента) или последний неоплаченный заказ клиента
    (по карточке или по номеру — заказ со звонка мог лечь на другую карточку того же номера)."""
    postcall = context.get("surface") == "postcall"
    cid = context.get("current_contact_id") if postcall else None
    cid = cid or args.get("agent_contact_id") or context.get("current_contact_id")
    contact = _contact(db, user.id, cid)
    ref = str(args.get("order_number") or "").strip().lstrip("№").strip()
    if ref:
        o = osvc.find_by_number(db, user.id, ref)
        if o is None:
            try:
                o = osvc.get_order(db, user.id, ref)
            except osvc.OrderError:
                o = None
        if o is None:
            raise osvc.OrderError(f"Заказ {ref} не найден")
        if not _same_client(o, contact):
            raise osvc.OrderError("Это заказ другого клиента")
        return o
    if contact is None:
        raise osvc.OrderError("Не понятно, за какой заказ чек — назови номер заказа")
    border = osvc.now_utc() - timedelta(days=RECEIPT_ORDER_DAYS)
    rows = [o for o in osvc.contact_orders(db, user.id, contact=contact, phone=contact.phone, days=RECEIPT_ORDER_DAYS,
                                           limit=10) if osvc._aware(o.created_at) >= border]
    unpaid = [o for o in rows if not o.paid and o.status != "done"]   # выданный без отметки — наличные курьеру
    online = [o for o in unpaid if (o.payment_method or "") in ONLINE_METHODS]
    if online or unpaid:
        return (online or unpaid)[0]
    if rows:
        return rows[0]          # уже оплачен — ответим «оплата уже получена»
    raise osvc.OrderError("У клиента нет заказа, который ждёт оплату. Сначала оформи заказ (create_order)")


def _paid_by_this(db: Session, user, fp: str, args: Dict[str, Any], context: Dict[str, Any]):
    """Клиент прислал тот же чек ещё раз — заказ, который этот чек уже оплатил (ответим «оплата уже получена»)."""
    if args.get("order_number"):
        return None
    from backend.models.order import Order
    postcall = context.get("surface") == "postcall"
    cid = context.get("current_contact_id") if postcall else None
    contact = _contact(db, user.id, cid or args.get("agent_contact_id") or context.get("current_contact_id"))
    try:
        rows = (db.query(Order).filter(Order.user_id == user.id, Order.paid.is_(True),
                                       Order.payment_info["fingerprint"].astext == fp).limit(3).all())
    except Exception:
        db.rollback()
        return None
    for o in rows:
        if _same_client(o, contact):
            return o
    return None


def _used_elsewhere(db: Session, user_id, fp: str, order_id) -> bool:
    """Этот чек уже закрыл другой заказ или предоплату записи."""
    from sqlalchemy import text
    row = db.execute(text("SELECT 1 FROM orders WHERE user_id = :u AND id <> :o "
                          "AND payment_info->>'fingerprint' = :fp AND payment_info->>'status' = 'ok' LIMIT 1"),
                     {"u": str(user_id), "o": str(order_id), "fp": fp}).first()
    if row is not None:
        return True
    try:
        from backend.services import cashbox
        return cashbox._existing_receipt(db, user_id, f"prepay-receipt:{fp}:0") is not None
    except Exception:
        db.rollback()
        return False


def order_uses_receipt(db: Session, user_id, fp: str) -> bool:
    """Для проверки предоплаты записи: этим чеком уже оплачен заказ."""
    from sqlalchemy import text
    try:
        return db.execute(text("SELECT 1 FROM orders WHERE user_id = :u AND payment_info->>'fingerprint' = :fp "
                               "AND payment_info->>'status' = 'ok' LIMIT 1"),
                          {"u": str(user_id), "fp": fp}).first() is not None
    except Exception:
        db.rollback()
        return False


def run(db: Session, user, args: Dict[str, Any], context: Dict[str, Any]) -> str:
    from backend.models.agent_file import AgentFile
    from backend.services import prepay_receipt as pr

    try:
        fid = _uuid.UUID(str(args.get("file_id") or ""))
    except ValueError:
        return _dump({"ok": False, "error": "Нужен file_id чека из строки вложения [file_id=…]"})
    f = db.query(AgentFile).filter(AgentFile.id == fid, AgentFile.user_id == user.id).first()
    if f is None:
        return _dump({"ok": False, "error": "Файл чека не найден"})
    text = (f.extracted_text or "").strip()
    if not text or f.status == "processing":
        return _dump({"ok": False, "error": "Чек ещё не распознан или на нём нет текста — попроси клиента прислать "
                                            "скриншот чётче или передай администратору"})
    fp = pr.fingerprint(text)
    try:
        o = _paid_by_this(db, user, fp, args, context) or _order_for(db, user, args, context)
    except osvc.OrderError as e:
        return _dump({"ok": False, "error": str(e)})
    if o.paid:
        out = {"ok": True, "already": True, "order": f"№ {o.number}", "say": f"Оплата заказа № {o.number} уже получена"}
        try:
            other = _order_for(db, user, {k: v for k, v in args.items() if k != "order_number"}, context)
        except osvc.OrderError:
            other = None
        if other is not None and other.id != o.id and needs_payment(other):
            out["next"] = (f"Этот чек уже засчитан за заказ № {o.number}. За заказ № {other.number} "
                           f"({osvc.money(other.total)}) нужен свой чек — мягко попроси его.")
        return _dump(out)
    name, phone = recipient(db, user.id)
    if not (name or phone):
        _note_failed(o, f, ["в настройках заказов не указан получатель перевода"])
        db.commit()
        _notify(user.id, o.id, None, ["в настройках заказов не указан получатель перевода — проверьте чек сами"])
        return _dump({"ok": False, "needs_admin": True,
                      "error": "В настройках заказов не указан получатель перевода — проверить чек сам не могу. "
                               "Скажи клиенту, что чек получил и администратор подтвердит оплату в ближайшие минуты."})
    today = osvc.now_utc().astimezone(osvc.BISHKEK).date()
    res = pr.check_text(text, recipient_name=name, recipient_phone=phone, amount_due=float(o.total or 0), today=today,
                        due_label="сумма заказа", payee="")
    if res["ok"] and _used_elsewhere(db, user.id, fp, o.id):
        res["ok"] = False
        res["problems"].append("этот чек уже присылали за другой заказ")
    if not res["ok"]:
        _note_failed(o, f, res["problems"])
        db.commit()
        _notify(user.id, o.id, res.get("amount"), res["problems"])
        return _dump({"ok": False, "order": f"№ {o.number}", "problems": res["problems"],
                      "next": "Заказ не отмечен оплаченным. Мягко скажи клиенту, что не сходится, и попроси прислать "
                              "верный чек. Настаивает, что всё правильно, — notify_owner_handoff."})
    now = osvc.now_utc()
    o.paid = True
    o.paid_at = now
    if not o.payment_method:
        o.payment_method = "qr"
    o.payment_info = {"status": "ok", "by": "receipt", "file_id": str(f.id), "fingerprint": fp,
                      "amount": res.get("amount"), "date": res["date"].isoformat() if res.get("date") else None,
                      "checked_at": now.isoformat()}
    try:
        from backend.services import activity
        activity.log(db, user.id, "order.paid", "payment", f"Заказ № {o.number}: оплата {osvc.money(o.total)} — "
                     "чек проверен агентом", object_id=o.id, source="bot", meta={"order_id": str(o.id)})
    except Exception as e:
        logger.debug(f"[ORDER-PAY] activity skipped: {e}")
    db.commit()
    _notify(user.id, o.id, res.get("amount"), None)
    food = osvc.is_food(user)
    cfg = osvc.get_settings(db, user.id)
    step = ("уже передан на кухню" if food else "передан в работу")
    when = f", {o.delivery_when}" if o.delivery_when else ""
    return _dump({"ok": True, "order": f"№ {o.number}", "paid": res.get("amount") or o.total,
                  "say": f"Оплата заказа № {o.number} получена",
                  "next": f"Поблагодари клиента одним тёплым сообщением: оплата получена, заказ № {o.number} {step}"
                          + (when if o.delivery_type != "pickup" or o.delivery_when else "")
                          + ". Дальше клиенту придут сообщения о заказе — повторять их не нужно."
                          + (" Кухня начнёт готовить сейчас." if cfg.get("pay_first") and food else "")})


def _note_failed(o, f, problems: List[str]) -> None:
    o.payment_info = {"status": "failed", "by": "receipt", "file_id": str(f.id), "problems": list(problems)[:5],
                      "checked_at": osvc.now_utc().isoformat()}


def _notify(owner_id, order_id, amount, problems: Optional[List[str]]) -> None:
    try:
        from backend.core.background_loop import submit
        submit(notify_owner(owner_id, order_id, amount, problems))
    except Exception as e:
        logger.warning(f"[ORDER-PAY] notify skipped: {e}")


def _amount(v) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return ""
    return osvc.money(x)


async def notify_owner(owner_id, order_id, amount, problems: Optional[List[str]]) -> bool:
    """Владельцу в Telegram-бот агента; при «кухня готовит после оплаты» — push сотрудникам «можно готовить»."""
    from backend.db.session import SessionLocal
    from backend.models.order import Order
    from backend.services.owner_notifications import _send
    db = SessionLocal()
    try:
        o = db.query(Order).filter(Order.id == order_id).first()
        agent = _agent(db, owner_id)
        if o is None:
            return False
        who = (o.client_name or "Клиент") + (f" · {o.client_phone}" if o.client_phone else "")
        head = f"№ {o.number} · {osvc.money(o.total)}"
        if problems:
            text = (f"**🧾 Чек по заказу {head} не прошёл проверку**\n{who}\nПричина: " + "; ".join(problems)
                    + "\nПроверьте чек в «Чатах» и отметьте оплату в «Заказах» сами.")
        else:
            text = (f"**✅ Заказ {head} оплачен по чеку**\n{who}"
                    + (f"\nВ чеке: {_amount(amount)}" if amount else "") + "\nЧек проверен автоматически.")
        sent = bool(agent is not None and await _send(agent, db, text))
        if not problems and osvc.get_settings(db, owner_id).get("pay_first"):
            _push_paid(db, o)
        return sent
    except Exception as e:
        logger.warning(f"[ORDER-PAY] owner notify failed: {e}")
        return False
    finally:
        db.close()


def _push_paid(db: Session, o) -> None:
    """Кухня ждала оплату — оплачено, можно готовить (сотрудникам с разделом «Заказы»)."""
    try:
        from backend.models.team import TeamMember
        from backend.services import booking_alerts
        from backend.services.team_service import clean_permissions
        title = f"Заказ № {o.number} оплачен — можно готовить"
        body = osvc.items_text(o.items or [], limit=5)
        url = f"/static/orders.html?order={o.id}"
        members = db.query(TeamMember).filter(TeamMember.owner_id == o.user_id, TeamMember.is_active.is_(True)).all()
        for m in members:
            if "orders" in clean_permissions(m.permissions):
                booking_alerts._send(o.user_id, str(m.id), title, body, url, f"od-{o.id}")
        booking_alerts._send(o.user_id, None, title, body, url, f"od-{o.id}")
    except Exception as e:
        logger.warning(f"[ORDER-PAY] push skipped: {e}")


# ───────────────────────────── страховка: QR после заказа ─────────────────────────────

def _naive(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


async def ensure_qr_after_run(agent_call_id, call_direction: str, since: datetime) -> Optional[Dict[str, Any]]:
    """После разбора: заказ клиента, оформленный в этом разборе (у звонка — за время звонка), ждёт оплату по QR,
    а QR после его оформления клиенту не уходил → отправить QR с подписью. Своя сессия БД, ошибки не бросает."""
    from backend.db.session import SessionLocal
    db = SessionLocal()
    try:
        return await _ensure(db, agent_call_id, call_direction, since)
    except Exception as e:
        db.rollback()
        logger.warning(f"[ORDER-PAY] QR после разбора {agent_call_id} не отправлен: {e}")
        return None
    finally:
        db.close()


async def _ensure(db: Session, agent_call_id, call_direction: str, since: datetime) -> Optional[Dict[str, Any]]:
    from backend.models.agent_call import AgentCall
    from backend.models.agent_config import AgentConfig
    from backend.models.agent_contact import AgentContact
    from backend.services import agent_pause
    from backend.services.prepay_setup import qr_sent_since
    call = db.query(AgentCall).filter(AgentCall.id == agent_call_id).first()
    if call is None or not call.agent_contact_id:
        return None
    contact = db.query(AgentContact).filter(AgentContact.id == call.agent_contact_id).first()
    if contact is None:
        return None
    since_n = _naive(since)
    border = since_n.replace(tzinfo=timezone.utc)
    # по карточке или по номеру: заказ со звонка мог лечь на другую карточку того же номера
    rows = osvc.contact_orders(db, contact.user_id, contact=contact, phone=contact.phone, days=2, limit=20)
    due = [o for o in rows if needs_payment(o) and osvc._aware(o.created_at) >= border]
    if not due:
        return None
    o = due[0]
    qr = qr_file(db, contact.user_id)
    if not qr:
        return None
    if qr_sent_since(db, contact.id, qr["file_id"], min(_naive(o.created_at), since_n)):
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
    res = await send({"agent_contact_id": str(contact.id), "file_id": qr["file_id"],
                      "caption": _caption_for(db, contact.user_id, o, lang)},
                     str(contact.user_id), agent, db, **kw)
    logger.info(f"[ORDER-PAY] QR после заказа № {o.number} → {contact.id} ({channel}): "
                f"{res.get('ok')} {res.get('error') or ''}")
    return res
