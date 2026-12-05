"""
Предоплата по чеку перевода (Voksy Beauty, шаг 3.5 — без эквайринга; салон Тай Сабай, 01.12.2026).

Салон пишет в «Правилах записи» получателя перевода: имя (как в банке: «Айпери С.») и номер
(«0700 123 456»), QR кладёт в файлы агента. Клиент присылает скриншот или PDF чека — его текст уже
распознан (agent_media_service → agent_files.extracted_text). Сверку делает КОД, а не модель:

  * получатель — имя ИЛИ номер получателя видны в чеке (номер может быть частично скрыт:
    «+996 556 ***005» — видимые цифры должны совпасть, видно не меньше 4, последние 3 — обязательно);
  * сумма — в чеке есть сумма не меньше предоплаты;
  * дата — если в чеке есть дата, она не старше 3 дней;
  * повтор — номер операции (или отпечаток текста чека) не использовался для другой записи.

Сошлось → чек предоплаты в кассе (способ «QR»; повторный вызов не задваивает) → запись «подтвердил»,
владельцу — сообщение в Telegram. Не сошлось → понятные причины модели, запись не трогаем.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Dict, List, Optional

if TYPE_CHECKING:   # модуль сверки грузится и без SQLAlchemy (тест без базы)
    from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

MAX_AGE_DAYS = 3
MIN_VISIBLE_DIGITS = 4

TOOL = {
    "type": "function",
    "name": "check_prepay_receipt",
    "description": (
        "Онлайн-запись: проверить чек предоплаты, который прислал клиент (скриншот или PDF перевода). "
        "Вызывай, как только клиент прислал чек после записи: file_id — из строки вложения [file_id=…]. "
        "Код сам сверит получателя (имя или номер салона), сумму, дату и что чек не присылали раньше. "
        "ok=true — предоплата принята, запись подтверждена: поблагодари и отправь клиенту то, что в next. "
        "ok=false — мягко скажи клиенту, что именно не сходится (problems), и попроси верный чек; "
        "клиент настаивает, что всё верно, — передай администратору (notify_owner_handoff)."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "file_id": {"type": "string", "description": "id вложения с чеком из [file_id=…]"},
            "booking_id": {"type": "string", "description": "Id записи. Пусто — ближайшая запись клиента с предоплатой"},
        },
        "required": ["file_id"],
    },
}

_CYR_LAT = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i",
            "й": "i", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
            "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "", "ы": "y", "ь": "",
            "э": "e", "ю": "yu", "я": "ya", "ң": "n", "ө": "o", "ү": "u"}
_MONTHS = {"янв": 1, "фев": 2, "мар": 3, "апр": 4, "мая": 5, "май": 5, "июн": 6, "июл": 7, "авг": 8, "сен": 9,
           "окт": 10, "ноя": 11, "дек": 12}


def _lat(s: str) -> str:
    return "".join(_CYR_LAT.get(ch, ch) for ch in s.lower())


def _norm_letters(s: str) -> str:
    return re.sub(r"[^a-zа-яёңөү]", "", (s or "").lower())


# ───────────────────────────── разбор текста чека ─────────────────────────────

def name_matches(text: str, name: str) -> bool:
    """Главное слово имени получателя (≥3 букв) есть в чеке — кириллицей или латиницей, по основе."""
    words = [w for w in re.split(r"[\s.,]+", (name or "").lower()) if len(_norm_letters(w)) >= 3]
    if not words:
        return False
    low = (text or "").lower()
    lat = _lat(low)
    for w in words:
        w = _norm_letters(w)
        stem = w[:max(4, len(w) - 2)]
        if stem in low or _lat(stem) in lat:
            return True
    return False


_PHONE_CAND = re.compile(r"(?:\+?\s*\(?\d[\d\s\-()*xX•·.]{6,22}[\d*xX•])")


def phone_matches(text: str, phone: str) -> bool:
    """Номер получателя в чеке, в том числе частично скрытый звёздочками. Сравнение с конца, по 9 цифрам."""
    target = re.sub(r"\D", "", phone or "")[-9:]
    if len(target) < 7:
        return False
    for m in _PHONE_CAND.finditer(text or ""):
        raw = m.group(0)
        chars = [("*" if c in "*xX•·" else c) for c in raw if c.isdigit() or c in "*xX•·"]
        if raw.count(".") > 1 and "*" not in chars:       # 21.11.2026 — дата, не номер
            continue
        seq = "".join(chars)[-9:]
        if len(seq) < 9:
            continue
        visible = sum(1 for c in seq if c.isdigit())
        if visible < MIN_VISIBLE_DIGITS or not seq[-3:].isdigit():
            continue
        if all(a == "*" or a == b for a, b in zip(seq, target)):
            return True
    return False


_AMOUNT_RE = re.compile(
    r"(\d{1,3}(?:[   ]\d{3})+|\d+)(?:[.,](\d{1,2}))?\s*(?:сом\b|сом\.|kgs\b|с\b|⃀|som\b)",
    re.IGNORECASE)
_AMOUNT_LABEL_RE = re.compile(
    r"(?:сумма|итого|переведено|списано|amount|сумма перевода)[^\d\n]{0,25}"
    r"(\d{1,3}(?:[   ]\d{3})+|\d+)(?:[.,](\d{1,2}))?", re.IGNORECASE)


def amounts(text: str) -> List[float]:
    """Суммы с валютой или после «Сумма / Итого»."""
    out: List[float] = []
    for rx in (_AMOUNT_LABEL_RE, _AMOUNT_RE):
        for m in rx.finditer(text or ""):
            try:
                v = float(re.sub(r"\D", "", m.group(1)) + ("." + m.group(2) if m.group(2) else ""))
            except ValueError:
                continue
            if 0 < v < 10_000_000:
                out.append(v)
    return out


def receipt_dates(text: str, today: date) -> List[date]:
    out: List[date] = []
    for m in re.finditer(r"\b(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})\b", text or ""):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        y = y + 2000 if y < 100 else y
        try:
            out.append(date(y, mo, d))
        except ValueError:
            pass
    for m in re.finditer(r"\b(\d{1,2})\s+([а-я]{3,})\.?(?:\s+(\d{4}))?", (text or "").lower()):
        mo = _MONTHS.get(m.group(2)[:3])
        if not mo:
            continue
        y = int(m.group(3)) if m.group(3) else today.year
        try:
            dt = date(y, mo, int(m.group(1)))
        except ValueError:
            continue
        if not m.group(3) and dt > today + timedelta(days=1):
            dt = date(y - 1, mo, int(m.group(1)))
        out.append(dt)
    return out


_TXN_RE = re.compile(
    r"(?:№|номер|id|квитанци\w*|операци\w*|транзакци\w*|чек\w*)\s*(?:операции|транзакции|платежа|чека)?"
    r"\s*[:№#]?\s*([A-Za-z0-9\-]{6,40})", re.IGNORECASE)


def fingerprint(text: str) -> str:
    """Номер операции из чека, иначе отпечаток самого текста — чтобы один чек не закрыл две записи."""
    for m in _TXN_RE.finditer(text or ""):
        tok = m.group(1)
        if sum(c.isdigit() for c in tok) >= 6:
            return "txn:" + re.sub(r"[^A-Za-z0-9]", "", tok).upper()[:40]
    norm = re.sub(r"[^0-9a-zа-я]", "", (text or "").lower())
    return "txt:" + hashlib.sha1(norm.encode("utf-8")).hexdigest()[:24]


def check_text(text: str, *, recipient_name: str, recipient_phone: str, amount_due: float,
               today: date, due_label: str = "предоплата", payee: str = "салона") -> Dict[str, Any]:
    """Сверка текста чека с реквизитами салона (или кафе — order_payment). → {ok, problems, name, phone, amount, date}."""
    problems: List[str] = []
    by_name = bool(recipient_name) and name_matches(text, recipient_name)
    by_phone = bool(recipient_phone) and phone_matches(text, recipient_phone)
    if not (by_name or by_phone):
        who = f"получателя {payee}".strip()
        problems.append(f"в чеке не видно {who} (ни имени, ни номера) — похоже, перевод на другой счёт")
    found = amounts(text)
    best = max(found) if found else None
    if not found:
        problems.append("в чеке не видно суммы перевода")
    elif amount_due and not any(v + 0.01 >= amount_due for v in found):
        problems.append(f"сумма в чеке {int(best) if best == int(best) else best} сом, а {due_label} {int(amount_due)} сом")
    dates = receipt_dates(text, today)
    fresh = [d for d in dates if today - timedelta(days=MAX_AGE_DAYS) <= d <= today + timedelta(days=1)]
    if dates and not fresh:
        problems.append(f"чек от {max(dates).strftime('%d.%m.%Y')} — старше {MAX_AGE_DAYS} дней")
    return {"ok": not problems, "problems": problems, "name": by_name, "phone": by_phone,
            "amount": best, "date": (max(fresh) if fresh else (max(dates) if dates else None))}


# ───────────────────────────── инструмент ─────────────────────────────

def _dump(d: Dict[str, Any]) -> str:
    return json.dumps(d, ensure_ascii=False, default=str)


def _group(db: Session, user, args: Dict[str, Any], context: Dict[str, Any]) -> list:
    """Записи, за которые этот чек: указанная (и её группа на то же время) или ближайшая с предоплатой."""
    from backend.services import booking_service as bs
    cid = context.get("current_contact_id") if context.get("surface") == "postcall" else None
    cid = cid or args.get("agent_contact_id") or context.get("current_contact_id")
    rows = bs.upcoming_for_contact(db, user.id, cid, limit=10) if cid else []
    if args.get("booking_id"):
        b = bs.get_booking(db, user.id, args["booking_id"])
        if b is None:
            raise bs.BookingError("Запись не найдена")
        if cid and str(b.contact_id or "") != str(cid):
            raise bs.BookingError("Это запись другого клиента")
        rows = [b] + [r for r in rows if r.id != b.id]
        anchor = b
    else:
        due = [r for r in rows if float(r.prepay_amount or 0) > 0 and r.prepaid_at is None]
        paid = [r for r in rows if float(r.prepay_amount or 0) > 0 and r.prepaid_at is not None]
        if not due and not paid:
            raise bs.BookingError("У клиента нет записи, которая ждёт предоплату")
        anchor = due[0] if due else paid[0]       # уже оплачено — ответим «предоплата уже получена»
    st = bs._aw(anchor.start_at)
    return [r for r in rows if r.status in ("booked", "confirmed") and bs._aw(r.start_at) == st
            and (r.id == anchor.id or r.prepaid_at is None or anchor.prepaid_at is not None)]


def run(db: Session, user, args: Dict[str, Any], context: Dict[str, Any]) -> str:
    from backend.models.agent_file import AgentFile
    from backend.services import booking_service as bs
    from backend.services import cashbox
    import uuid as _uuid

    try:
        fid = _uuid.UUID(str(args.get("file_id") or ""))
    except ValueError:
        return _dump({"ok": False, "error": "Нужен file_id чека из строки вложения [file_id=…]"})
    f = db.query(AgentFile).filter(AgentFile.id == fid, AgentFile.user_id == user.id).first()
    if f is None:
        return _dump({"ok": False, "error": "Файл чека не найден"})
    text = (f.extracted_text or "").strip()
    if not text or f.status == "processing":
        return _dump({"ok": False, "error": "Чек ещё не распознан или на нём нет текста — попроси клиента "
                                            "прислать скриншот чётче или передай администратору"})
    cfg = bs.settings_of(bs.get_page(db, user, create=False))
    name, phone = (cfg.get("prepay_recipient_name") or "").strip(), (cfg.get("prepay_recipient_phone") or "").strip()
    try:
        group = _group(db, user, args, context)
    except bs.BookingError as e:
        return _dump({"ok": False, "error": str(e)})
    due_total = sum(float(b.prepay_amount or 0) for b in group if b.prepaid_at is None)
    if not group:
        return _dump({"ok": False, "error": "Запись для этого чека не найдена"})
    if due_total <= 0:
        return _dump({"ok": True, "already": True, "say": "Предоплата по этой записи уже получена"})
    if not (name or phone):
        _notify(user.id, group[0].id, f, None, ["в правилах записи не указан получатель перевода — проверьте чек сами"])
        return _dump({"ok": False, "needs_admin": True,
                      "error": "В правилах записи не указан получатель перевода — проверить чек сам не могу. "
                               "Скажи клиенту, что чек получил и администратор подтвердит в течение часа."})

    today = bs.to_local(bs.now_utc()).date()
    res = check_text(text, recipient_name=name, recipient_phone=phone, amount_due=due_total, today=today)
    fp = fingerprint(text)
    if res["ok"]:
        old = cashbox._existing_receipt(db, user.id, f"prepay-receipt:{fp}:0")
        if old is not None and str(old.booking_id) not in {str(b.id) for b in group}:
            res["ok"] = False
            res["problems"].append("этот чек уже присылали для другой записи")
        else:
            from backend.services.order_payment import order_uses_receipt
            if order_uses_receipt(db, user.id, fp):          # этим чеком уже оплачен заказ
                res["ok"] = False
                res["problems"].append("этим чеком уже оплачен заказ")
    if not res["ok"]:
        _notify(user.id, group[0].id, f, res, res["problems"])
        return _dump({"ok": False, "problems": res["problems"],
                      "next": "Запись не подтверждена. Мягко скажи клиенту, что не сходится, и попроси прислать "
                              "верный чек. Настаивает, что всё правильно, — notify_owner_handoff."})

    paid_total = float(res["amount"] or due_total)
    left = paid_total
    for i, b in enumerate(group):
        need = float(b.prepay_amount or 0) if b.prepaid_at is None else 0.0
        if need <= 0 or left + 0.01 < need:
            continue
        take = need
        try:
            cashbox.pay(db, user, b.id, [{"method": "qr", "amount": round(take, 2)}],
                        f"prepay-receipt:{fp}:{i}", prepay=True,
                        comment=f"Предоплата по чеку из переписки (проверено автоматически)")
        except cashbox.CashError as e:
            logger.warning(f"[PREPAY-RECEIPT] pay failed for {b.id}: {e}")
            if b.prepaid_at is None:
                b.prepaid_at = bs.now_utc()
        left -= take
        if b.status == "booked":
            b.status = "confirmed"
    bs.notify_changed(db, user.id)
    db.commit()
    _notify(user.id, group[0].id, f, res, None)
    address = cfg.get("address") or ""
    return _dump({"ok": True, "paid": paid_total, "bookings": [str(b.id) for b in group],
                  "say": "Предоплата получена, время закреплено",
                  "next": "Поблагодари клиента, скажи, что предоплата получена и время закреплено за ним"
                          + (f", напомни адрес: {address}" if address else "") + ". Одним тёплым сообщением."})


def _notify(owner_id, booking_id, f, res: Optional[Dict[str, Any]], problems: Optional[List[str]]) -> None:
    try:
        from backend.core.background_loop import submit
        submit(_notify_owner(owner_id, booking_id, str(f.id), res and res.get("amount"), problems))
    except Exception as e:
        logger.warning(f"[PREPAY-RECEIPT] notify skipped: {e}")


async def _notify_owner(owner_id, booking_id, file_id: str, amount, problems: Optional[List[str]]) -> bool:
    from backend.db.session import SessionLocal
    from backend.models.agent_config import AgentConfig
    from backend.models.booking import Booking
    from backend.services import booking_service as bs
    from backend.services.owner_notifications import _send
    db = SessionLocal()
    try:
        b = db.query(Booking).filter(Booking.id == booking_id).first()
        agent = db.query(AgentConfig).filter(AgentConfig.user_id == owner_id).order_by(AgentConfig.created_at).first()
        if b is None or agent is None:
            return False
        who = f"{b.client_name or 'Клиент'}" + (f" · {b.client_phone}" if b.client_phone else "")
        when = f"{bs.fmt_local(b.start_at)}" + (f" — {b.service_title}" if b.service_title else "")
        if problems:
            text = ("**🧾 Чек предоплаты не прошёл проверку**\n" + who + "\n" + when + "\nПричина: "
                    + "; ".join(problems) + "\nПроверьте чек в «Чатах» и подтвердите запись сами.")
        else:
            text = ("**✅ Предоплата получена по чеку**\n" + who + "\n" + when
                    + (f"\nСумма: {int(amount) if amount == int(amount) else amount} сом" if amount else "")
                    + "\nЗапись подтверждена, чек — в «Кассе».")
        return await _send(agent, db, text)
    except Exception as e:
        logger.warning(f"[PREPAY-RECEIPT] owner notify failed: {e}")
        return False
    finally:
        db.close()
