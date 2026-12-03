"""
Интим-намёки в переписке — отказ и закрытый чат КОДОМ (03.12.2026, массажный салон Тай Сабай).

Переписка 02.12.2026: клиент написал «Возбуждение болуп кетсекчи» (а если будет возбуждение), администратор
ответил, что салон оказывает только оздоровительный массаж, клиент подтвердил «Ии, негизи айтам да», а бот
следом подтвердил ему запись: «Эламан, түшүнүктүү. Анда 5-декабрь, саат 19:00 күтөбүз». В инструкции салона
было «повторный намёк — блокировка», модель не справилась. Владелец: «даже намёк, подача на такую тему —
агент сразу отказывается и запрещает; запретные слова — в коде и в промпте».

Как работает (до разбора, модель такое сообщение не видит):
  * включено: настройка агента `intimate_guard` (NULL — по нише: «Массаж и СПА» — да, остальные — нет;
    у салонов красоты «интимная зона» — обычная депиляция, поэтому не включаем им по умолчанию);
  * слова: встроенный список (русский, кыргызский, латиница) + свои слова владельца `forbidden_words`;
  * нашлось → ОДНО сообщение клиенту (текст кода, на его языке), пауза бота навсегда во всех мессенджерах,
    карточка в «Не звонить» (spam_guard.block, причина intimate), будущие записи клиента отменены,
    владельцу — Telegram и push: кто, что написал, какие записи отменены.
Модель может сделать то же самое сама: block_spam_contact(reason="intimate") — тот же путь (close_chat).
"""
import re
from typing import List, Optional

from backend.core.logging import get_logger

logger = get_logger(__name__)

AUTO_NICHES = ("massage_spa",)
PAUSE_REASON = "spam"
MAX_WORDS = 100

# Встроенный список: корни слов с левой границей слова. Узкий — чтобы не закрыть чат обычному клиенту
# («массаж всего тела», «нужно ли раздеваться», «мастер-девушка есть?» сюда не попадают — это решает модель).
BUILTIN_PATTERNS = (
    r"интим",                                   # интим, интимные услуги, интимчик
    r"секс(?!ен)", r"sex",                      # «сексен» — по-кыргызски «восемьдесят»
    r"эрот", r"erot",
    r"возбу[жд]",                               # возбуждение, возбудиться — и в кыргызской речи
    r"с\s+продолжени",                          # «массаж с продолжением»
    r"(?:happy|хэппи|хеппи|хэпи|хепи)[\s-]*(?:end|энд|енд)",
    r"приятн\w*\s+(?:окончани|финал|завершени)",
    r"(?:боди|body)[\s-]*(?:ту|to|2)[\s-]*(?:боди|body)",
    r"боди[\s-]*массаж",
    r"тантр", r"tantr",
    r"лингам", r"lingam", r"йони\b", r"yoni\b",
    r"оргазм", r"orgasm",
    r"отсос", r"мастурб", r"дроч", r"подроч",   # «минет» — нет: по-кыргызски «(он) сядет (в такси)»
    r"стриптиз", r"striptease",
    r"эскорт", r"escort", r"проститут", r"шлюх",
    r"сиськ", r"титьк",
    r"жыныстык",                                # кырг. «сексуальный»
)
_BUILTIN_RE = re.compile(r"\b(?:" + "|".join(BUILTIN_PATTERNS) + r")", re.IGNORECASE)
# Служебные вставки платформы в текст сообщения (карточка рекламы Click-to-WhatsApp) — не слова клиента
_ANNOTATION_RE = re.compile(r"\[Клиент пришёл из рекламы[^\]]*\]", re.IGNORECASE)

REASON_TEXT = "интим-намёки: салон таких услуг не оказывает"


def _norm(text: str) -> str:
    t = _ANNOTATION_RE.sub(" ", str(text or ""))
    return " ".join(t.lower().replace("ё", "е").split())


def clean_words(raw) -> str:
    """Свои слова владельца: через запятую или с новой строки, без повторов, ≤ MAX_WORDS, каждое ≤ 40 символов."""
    out: List[str] = []
    for part in re.split(r"[,;\n]+", str(raw or "")):
        w = " ".join(part.lower().replace("ё", "е").split())[:40].strip()
        if len(w) >= 3 and w not in out:
            out.append(w)
        if len(out) >= MAX_WORDS:
            break
    return ", ".join(out)


def _owner_niche(agent) -> str:
    try:
        from sqlalchemy.orm import object_session
        from backend.models.user import User
        s = object_session(agent)
        if s is None:
            return ""
        u = s.query(User.business_niche).filter(User.id == agent.user_id).first()
        return (u[0] or "") if u else ""
    except Exception:
        return ""


def enabled(agent) -> bool:
    if agent is None:
        return False
    v = getattr(agent, "intimate_guard", None)
    if v is not None:
        return bool(v)
    return _owner_niche(agent) in AUTO_NICHES


def match(agent, text: str) -> Optional[str]:
    """Сработавшее слово (как в тексте) или None. Свои слова владельца действуют, только когда защита включена."""
    if not enabled(agent):
        return None
    t = _norm(text)
    if not t:
        return None
    m = _BUILTIN_RE.search(t)
    if m:
        return m.group(0)
    for w in [x.strip() for x in (getattr(agent, "forbidden_words", None) or "").split(",") if x.strip()]:
        if re.search(r"\b" + re.escape(w), t):
            return w
    return None


RECENT_HOURS = 24


def match_recent(db, agent, contact, hours: int = RECENT_HOURS):
    """(слово, сообщение) в недавних сообщениях клиента или (None, None).

    Переписка 02.12.2026: намёк пришёл, администратор ответил сам (бот на паузе 30 мин), а после паузы бот
    разбирал только «Ии / Негизи айтам да» — без запретных слов — и подтвердил запись. Поэтому смотрим и
    сообщения клиента за последние сутки — кроме тех, что были до того, как владелец сам включил бота."""
    if not enabled(agent) or contact is None:
        return None, None
    from datetime import datetime, timedelta
    since = datetime.utcnow() - timedelta(hours=hours)
    mem = contact.memory if isinstance(contact.memory, dict) else {}
    cleared = mem.get("guard_cleared_at")
    if cleared:
        try:
            since = max(since, datetime.fromisoformat(str(cleared)))
        except ValueError:
            pass
    from backend.services.silence_call import _models
    for _, model in _models():
        try:
            rows = (db.query(model.body).filter(model.agent_contact_id == contact.id, model.direction == "inbound",
                                                model.created_at >= since)
                    .order_by(model.created_at.desc()).limit(30).all())
        except Exception:
            db.rollback()
            continue
        for (body,) in rows:
            hit = match(agent, body or "")
            if hit:
                return hit, body
    return None, None


def refusal_text(agent, lang: str) -> str:
    massage = _owner_niche(agent) in AUTO_NICHES
    if lang == "ky":
        if massage:
            return ("Биздин салондо ден соолук үчүн, классикалык жана SPA-массаж гана жасалат. "
                    "Интим кызмат жок, ошондуктан сизди жазып коё албайбыз. Жакшы калыңыз.")
        return "Биз интим мүнөздөгү кызмат көрсөтпөйбүз, ошондуктан жардам бере албайбыз. Жакшы калыңыз."
    if massage:
        return ("Наш салон оказывает только оздоровительный, классический и SPA-массаж. "
                "Интимных услуг у нас нет, поэтому записать вас не сможем. Всего доброго.")
    return "Мы не оказываем услуг интимного характера, поэтому помочь вам не сможем. Всего доброго."


# Частые кыргызские слова и окончания в коротких сообщениях без букв ң/ө/ү («болуп кетсекчи»)
_KY_MARK_RE = re.compile(
    r"\b(?:болуп|болот|болобу|барбы|жокпу|кетсек\w*|эмне|эмнеге|кандай|керек|негизи|айтам|ооба|азыр|мага|"
    r"сага|деп|менен|канча|жакшы|рахмат|кечиресиз|салам|бизге|сизге|келем|барам)\b|\w+(?:секчи|сакчы|сокчу)\b"
)


def _lang(text: str) -> str:
    try:
        from backend.services.agent_voice_service import detect_language
        if detect_language(text or "", default="ru") == "ky":
            return "ky"
    except Exception:
        pass
    return "ky" if _KY_MARK_RE.search(_norm(text)) else "ru"


def _cancel_future_bookings(db, user, contact) -> List[str]:
    """Будущие записи клиента — отменить (бот ему отказал). Возвращает «5 дек 19:00 — Массаж» для владельца."""
    out: List[str] = []
    try:
        from backend.services import booking_service as bs
        rows = bs.upcoming_for_contact(db, user.id, contact.id, limit=10)
        for b in rows:
            try:
                bs.cancel_booking(db, user, b.id, reason="Бот закрыл чат: интим-намёки в переписке", source="bot")
                out.append(f"{bs.fmt_local(b.start_at)}" + (f" — {b.service_title}" if b.service_title else ""))
            except Exception as e:  # noqa: BLE001 — одна запись не мешает остальным
                logger.warning(f"[INTIMATE-GUARD] cancel booking {b.id}: {e}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[INTIMATE-GUARD] bookings of {contact.id}: {e}")
    return out


def _who(contact) -> str:
    name = (contact.name or "").strip()
    phone = (getattr(contact, "phone", "") or "").strip()
    if ":" in phone:
        phone = ""
    return " · ".join(x for x in (name, phone) if x) or "клиент"


def _clip(s: str, n: int = 160) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


async def close_chat(db, agent, user, contact, channel: Optional[str], client_text: str,
                     hit: Optional[str] = None, by: str = "code") -> dict:
    """
    Одно сообщение-отказ → пауза навсегда + «Не звонить» → отмена будущих записей → владельцу.
    Повторно (клиент уже закрыт) ничего не шлёт. by: code — сработало слово, model — решила модель.
    """
    from backend.services import agent_pause, notify_queue, spam_guard
    already = agent_pause.is_paused(contact) and (contact.ai_pause_reason or "") == PAUSE_REASON
    sent = False
    if not already and channel:
        text = refusal_text(agent, _lang(client_text))
        try:
            sent = await notify_queue.send_via(db, user, contact, text, channel, agent=agent)
        except Exception as e:  # noqa: BLE001 — отправка не мешает закрыть чат
            logger.warning(f"[INTIMATE-GUARD] refusal to {channel} failed: {e}")
    detail = _clip(client_text, 200)
    spam_guard.block(contact, agent, "intimate", detail)
    cancelled = [] if already else _cancel_future_bookings(db, user, contact)
    db.commit()
    logger.info(f"[INTIMATE-GUARD] contact {contact.id}: чат закрыт ({by}, слово «{hit or '—'}»), "
                f"отменено записей: {len(cancelled)}")
    if not already:
        lines = [f"🚫 Бот отказал и закрыл чат: {_who(contact)}.",
                 f"Клиент написал: «{_clip(client_text)}» — интим-намёк."]
        if cancelled:
            lines.append("Отменили его записи: " + "; ".join(cancelled) + ".")
        lines.append("Бот ему больше не отвечает и не звонит. Если это ошибка — включите бота в карточке клиента.")
        await _notify_owner(db, agent, contact, "\n".join(lines))
    return {"already": already, "sent": sent, "cancelled": cancelled}


async def _notify_owner(db, agent, contact, text_: str) -> None:
    try:
        from backend.services.owner_notifications import _send
        await _send(agent, db, text_)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[INTIMATE-GUARD] telegram to owner failed: {e}")
    try:
        from backend.services import push_service
        await push_service.send_to_user(agent.user_id, "Бот закрыл чат", _clip(text_, 180),
                                        url=f"/static/inbox.html?contact={contact.id}", tag=f"intimate-{contact.id}")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[INTIMATE-GUARD] push to owner failed: {e}")
