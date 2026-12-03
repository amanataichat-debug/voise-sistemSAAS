"""
Стоп-слова и лимит ответов бота — проверка КОДОМ до разбора моделью (03.12.2026, владелец).

Владелец: «пишут не клиенты, а любопытные — ядро, стек, как вы создали систему; и такие, кто пишет и пишет и
ничего не покупает, — бот должен сразу выключаться и замолкать, а не сливать токены».

1. Стоп-слова (`agent_configs.forbidden_words`, у ЛЮБОЙ ниши). Слово или фраза владельца в сообщении клиента —
   бот молча выключается в этом чате: пауза навсегда во всех мессенджерах, «Не звонить», заметка в карточке,
   владельцу — Telegram и push. Клиенту ничего не пишем (в отличие от интим-намёков, где один вежливый отказ).
   Одно слово — по началу слова без конечных гласных («ядро» → ядро, ядра, ядре). Фраза из нескольких слов —
   все её слова есть в сообщении в любом порядке, с любым окончанием («как вы создали систему» узнаёт
   «а как вы эту систему создали?»).
2. Лимит ответов (`reply_limit` за `reply_limit_days` дней, по умолчанию неделя). Ответ бота — серия его
   сообщений подряд (сообщение, разбитое на части, — один ответ). Бот ответил клиенту N раз за период, а клиент
   не записался, не заказал и не стоит в закрытом «успешном» этапе — бот молчит с ним, пока за период снова не
   останется места (окно скользящее: ответы старше периода не считаются), владельцу — одно сообщение.
   Купил / записался — лимит на этого клиента не действует.
"""
import re
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from backend.core.logging import get_logger

logger = get_logger(__name__)

PAUSE_REASON_LIMIT = "reply_limit"
REPLY_LIMIT_CHOICES = (0, 3, 5, 10, 15, 20, 30)
REPLY_DAYS_DEFAULT = 7
REPLY_DAYS_MAX = 90
MAX_STOP_WORDS = 100

# Примеры стоп-слов под нишу — подсказка в поле настроек. Общий спам (раскрутка, казино) уместен всем;
# дальше — то, что пишут «не клиенты» именно в этой сфере.
_SPAM_COMMON = "раскрутка, накрутка подписчиков, казино, ставки"
EXAMPLES_TECH = "ядро, какой стек, исходный код, архитектура системы, как вы создали систему, какая нейросеть"
EXAMPLES_BY_GROUP = {
    "booking": "накрутка отзывов, раскрутка, продвижение салона, казино",
    "shop": "дропшиппинг, оптом за полцены, раскрутка, накрутка подписчиков, казино",
    "deals": "без документов, обнал, раскрутка, накрутка подписчиков, казино",
    "auto": "скрутить пробег, перебить номер, без документов, раскрутка",
    "food": "накрутка отзывов, раскрутка, продвижение, казино",
    "education": "купить диплом, ответы на экзамен, сделайте за меня, раскрутка",
}
EXAMPLES_BY_NICHE = {
    "massage_spa": "интимчик, с продолжением, выезд к мужчине, " + _SPAM_COMMON,
    "b2b_services": EXAMPLES_TECH,
    "clinic": "справку без осмотра, больничный купить, рецепт без врача, раскрутка",
    "dentistry": "справку без осмотра, раскрутка, накрутка отзывов",
}


def _owner(agent):
    from backend.services.intimate_guard import _owner_user
    return _owner_user(agent)


def stop_word_examples(agent) -> str:
    """Подсказка «например: …» под нишу владельца. Админ платформы (свой агент) — технические вопросы о системе."""
    user = _owner(agent)
    if user is not None and getattr(user, "is_admin", False):
        return EXAMPLES_TECH
    niche = (getattr(user, "business_niche", None) or "") if user is not None else ""
    if niche in EXAMPLES_BY_NICHE:
        return EXAMPLES_BY_NICHE[niche]
    try:
        from backend.services import niche_catalog
        group = (niche_catalog.niche(niche) or {}).get("group") or ""
    except Exception:
        group = ""
    return EXAMPLES_BY_GROUP.get(group) or (EXAMPLES_TECH if niche in ("", "other") else _SPAM_COMMON)


# ───────────────────────────── стоп-слова ─────────────────────────────

def _norm(text: str) -> str:
    from backend.services.intimate_guard import _norm as norm
    return norm(text)


def stop_words(agent) -> List[str]:
    return [w for w in (x.strip() for x in (getattr(agent, "forbidden_words", None) or "").split(",")) if w][:MAX_STOP_WORDS]


def _stem(word: str) -> str:
    """Основа слова фразы: без 1–2 последних букв, чтобы узнавать любое окончание («систему» → «систе»)."""
    n = len(word)
    if n >= 6:
        return word[:-2]
    if n >= 4:
        return word[:-1]
    return word


_VOWEL_END = re.compile(r"[аеиоуыэюяйьъөүaeiouy]+$")


def _word_root(word: str) -> str:
    """Одно стоп-слово: без конечных гласных («ядро» → «ядр»: ядро, ядра, ядре), но не короче 3 букв;
    на согласную оставляем как есть («стек» не ловит «стену»)."""
    root = _VOWEL_END.sub("", word)
    return root if len(root) >= 3 else word


def _compile(phrase: str):
    words = re.findall(r"[\w'-]+", phrase.lower().replace("ё", "е"))
    if not words:
        return None
    if len(words) == 1:
        return [re.compile(r"\b" + re.escape(_word_root(words[0])))]
    out = []
    for w in words:
        if len(w) <= 3:
            out.append(re.compile(r"\b" + re.escape(w) + r"\b"))
        else:
            out.append(re.compile(r"\b" + re.escape(_stem(w))))
    return out


def stop_matcher(agent):
    """Проверка текста стоп-словами владельца → сработавшее слово или None; None вместо функции — слов нет."""
    rules = [(w, _compile(w)) for w in stop_words(agent)]
    rules = [(w, r) for w, r in rules if r]
    if not rules:
        return None

    def check(text: str) -> Optional[str]:
        t = _norm(text)
        if not t:
            return None
        for word, parts in rules:
            if all(p.search(t) for p in parts):
                return word
        return None
    return check


def match_stop(agent, text: str) -> Optional[str]:
    check = stop_matcher(agent)
    return check(text) if check else None


async def stop_chat(db, agent, user, contact, text: str, word: str) -> dict:
    """Стоп-слово: молча выключить бота в чате (пауза навсегда, «Не звонить», заметка) и сообщить владельцу."""
    from backend.services import agent_pause, spam_guard
    from backend.services.intimate_guard import PAUSE_REASON, _clip, _notify_owner, _who
    already = agent_pause.is_paused(contact) and (contact.ai_pause_reason or "") == PAUSE_REASON
    spam_guard.block(contact, agent, "stop_word", f"«{word}»: {_clip(text, 160)}")
    db.commit()
    logger.info(f"[STOP-WORDS] contact {contact.id}: бот выключен в чате (стоп-слово «{word}»)")
    if not already:
        await _notify_owner(db, agent, contact,
                            f"🤫 Бот замолчал в чате: {_who(contact)}.\n"
                            f"Клиент написал: «{_clip(text)}» — стоп-слово «{word}».\n"
                            "Бот ему больше не отвечает и сам не звонит, клиенту ничего не отправлено. "
                            "Если это ошибка — включите бота в карточке клиента.")
    return {"already": already}


# ───────────────────────────── лимит ответов ─────────────────────────────

def reply_limit(agent) -> Tuple[int, int]:
    """(сколько ответов, за сколько дней); (0, …) — выключено."""
    try:
        n = int(getattr(agent, "reply_limit", None) or 0)
    except (TypeError, ValueError):
        n = 0
    try:
        days = int(getattr(agent, "reply_limit_days", None) or REPLY_DAYS_DEFAULT)
    except (TypeError, ValueError):
        days = REPLY_DAYS_DEFAULT
    return max(0, n), min(max(1, days), REPLY_DAYS_MAX)


def reply_starts(rows) -> List[datetime]:
    """Начала ответов бота: серия исходящих сообщений бота подряд (без сообщения клиента или владельца между ними)
    — один ответ. rows: (created_at, direction, sent_by), по времени."""
    starts: List[datetime] = []
    in_run = False
    for at, direction, sent_by in rows:
        bot = direction == "outbound" and not sent_by
        if bot and not in_run:
            starts.append(at)
        in_run = bot
    return starts


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _timeline(db, contact_id, since: datetime):
    from backend.services.silence_call import _models
    # created_at сообщений — timestamp без пояса (UTC, datetime.utcnow)
    since_naive = _aware(since).astimezone(timezone.utc).replace(tzinfo=None)
    rows = []
    for _, model in _models():
        try:
            q = (db.query(model.created_at, model.direction, model.sent_by)
                 .filter(model.agent_contact_id == contact_id, model.created_at >= since_naive)
                 .order_by(model.created_at.desc()).limit(400))
            rows += [(_aware(r[0]), r[1], r[2]) for r in q.all() if r[0] is not None]
        except Exception as e:  # noqa: BLE001 — один канал не мешает остальным
            db.rollback()
            logger.warning(f"[REPLY-LIMIT] {model.__name__}: {e}")
    rows.sort(key=lambda r: r[0])
    return rows


def converted(db, agent, contact, since: datetime) -> bool:
    """Клиент купил: запись (не отменённая) за период или впереди, заказ за период, этап «успех» (won)."""
    try:
        from backend.core.pipeline_stages import get_agent_stages
        won = {s["key"] for s in get_agent_stages(agent) if s.get("kind") == "won"} | {"success"}
        if (getattr(contact, "status", None) or "") in won:
            return True
    except Exception:
        pass
    try:
        from sqlalchemy import or_
        from backend.models.booking import Booking
        if (db.query(Booking.id).filter(Booking.contact_id == contact.id, Booking.status != "cancelled",
                                       or_(Booking.created_at >= since, Booking.start_at >= since)).first()):
            return True
    except Exception:
        db.rollback()
    try:
        from backend.models.order import Order
        if (db.query(Order.id).filter(Order.contact_id == contact.id, Order.status != "cancelled",
                                     Order.created_at >= since).first()):
            return True
    except Exception:
        db.rollback()
    return False


def over_limit(db, agent, contact, now: Optional[datetime] = None) -> Optional[datetime]:
    """Бот исчерпал лимит с клиентом → до какого времени молчать (UTC); None — отвечать можно."""
    n, days = reply_limit(agent)
    if not n or contact is None:
        return None
    now = now or datetime.now(timezone.utc)
    since = now - timedelta(days=days)
    # Владелец сам включил бота после паузы по лимиту — прежние ответы не считаем
    mem = contact.memory if isinstance(getattr(contact, "memory", None), dict) else {}
    cleared = mem.get("guard_cleared_at")
    if cleared:
        try:
            since = max(since, _aware(datetime.fromisoformat(str(cleared))))
        except ValueError:
            pass
    starts = reply_starts(_timeline(db, contact.id, since))
    if len(starts) < n:
        return None
    if converted(db, agent, contact, since):
        return None
    return starts[-n] + timedelta(days=days)


async def apply_limit(db, agent, user, contact, until: datetime) -> None:
    from backend.services import agent_pause
    from backend.services.intimate_guard import _notify_owner, _who
    n, days = reply_limit(agent)
    minutes = max(1, int((until - datetime.now(timezone.utc)).total_seconds() // 60) + 1)
    agent_pause.set_pause(contact, minutes, PAUSE_REASON_LIMIT)
    db.commit()
    logger.info(f"[REPLY-LIMIT] contact {contact.id}: {n} ответов за {days} дн. без покупки — бот молчит до {until:%d.%m %H:%M}")
    try:
        from backend.core.timezone_utils import BISHKEK
        when = until.astimezone(BISHKEK).strftime("%d.%m в %H:%M")
    except Exception:
        when = until.strftime("%d.%m %H:%M UTC")
    await _notify_owner(db, agent, contact,
                        f"⏸ Бот замолчал с клиентом {_who(contact)}: ответил ему {n} раз за {days} дн., а клиент "
                        f"не записался и не купил (лимит ответов в «Правилах общения»).\n"
                        f"Снова ответит {when}. Если это ваш клиент — включите бота в карточке клиента сейчас.")
