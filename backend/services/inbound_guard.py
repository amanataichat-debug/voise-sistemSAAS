"""
Проверка входящего сообщения КОДОМ до разбора моделью (03.12.2026, салон Тай Сабай).

Вызывается из agent_orchestrator.handle_inbound_{whatsapp,telegram,instagram,webchat} после проверки паузы,
до запуска разбора. Три вещи, которые модель путала:

  1. Интим-намёки → отказ, закрытый чат, отмена записей, владельцу (services/intimate_guard.py).
     Разбор не запускается.
  2. «Вы ошиблись номером», «я не Алина» в ответ на автоматическое сообщение (напоминание, «оцените визит»)
     человеку, который нам раньше не писал: номер в карточке чужой. Бот один раз извиняется (текст кода),
     автоматические сообщения на этот номер больше не уходят, владельцу — исправить номер.
     Разбор не запускается (иначе бот продолжил бы говорить с чужим человеком как с «Алиной»).
  3. «Не пишите мне», «не звоните» — запомнить в карточке (services/call_policy.py). Разбор идёт: бот
     коротко отвечает на последнее сообщение, но сам больше не звонит и не пишет.
  4. Стоп-слова владельца (любая ниша) → бот молча выключается в чате; лимит ответов бота одному клиенту
     за период исчерпан, а клиент не купил → бот молчит до конца периода (services/chat_limits.py).
"""
import re
from datetime import datetime, timedelta, timezone
from typing import List

from backend.core.logging import get_logger

logger = get_logger(__name__)

WRONG_NUMBER_WINDOW = timedelta(days=4)   # автоматическое сообщение ушло не раньше

_WRONG_RE = re.compile(
    r"(?:ошиблись\s+номером|не\s+тот\s+номер|не\s+мой\s+номер|номер\s+не\s+мой|номер\s+ошибочн|"
    r"не\s+туда\s+(?:пишете|пишите|написали|попали)|вы\s+ошиблись|"
    r"я\s+у\s+вас\s+не\s+(?:был|была|проходил|проходила|записывал|записывалась)|"
    r"я\s+не\s+(?:проходил|проходила|записывался|записывалась|была\s+у\s+вас|был\s+у\s+вас)|"
    r"туура\s+эмес\s+номер|номер\s+туура\s+эмес|жаңылыш\s+(?:жаздыңыз|жаздыңар|номер|жазып)|"
    r"мен\s+(?:силерге|сиздерге)\s+(?:барган|келген)\s+жокмун)"
)


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().replace("ё", "е").split())


def detect_wrong_number(text: str, names: List[str]) -> bool:
    t = _norm(text)
    if not t:
        return False
    if _WRONG_RE.search(t):
        return True
    for name in names:
        n = _norm(name).replace("ё", "е")
        if len(n) < 2:
            continue
        if re.search(r"\bя\s+не\s+" + re.escape(n) + r"\b", t) or re.search(r"\bмен\s+" + re.escape(n) + r"\s+эмес", t):
            return True
    return False


def _last_auto_message(db, contact):
    """Последнее автоматическое сообщение клиенту (очередь отправок) за WRONG_NUMBER_WINDOW, если до него
    человек нам ни разу не писал — тогда «я не Алина» значит чужой номер, а не шутку старого клиента."""
    from backend.models.automation import NotificationQueue
    since = datetime.now(timezone.utc) - WRONG_NUMBER_WINDOW
    item = (db.query(NotificationQueue)
            .filter(NotificationQueue.contact_id == contact.id, NotificationQueue.status == "sent",
                    NotificationQueue.sent_at >= since)
            .order_by(NotificationQueue.sent_at.desc()).first())
    if item is None:
        return None
    from backend.services.silence_call import _models
    sent_at = item.sent_at.astimezone(timezone.utc).replace(tzinfo=None) if item.sent_at.tzinfo else item.sent_at
    for _, model in _models():
        try:
            earlier = db.query(model.id).filter(model.agent_contact_id == contact.id, model.direction == "inbound",
                                                model.created_at < sent_at - timedelta(seconds=5)).first()
        except Exception:
            db.rollback()
            continue
        if earlier is not None:
            return None
    return item


def _names_used(db, contact, item) -> List[str]:
    from backend.services.sip_gateway_service import first_name
    names = []
    fn = first_name(contact.name)
    if fn:
        names.append(fn)
    if item is not None and item.booking_id:
        try:
            from backend.models.booking import Booking
            b = db.query(Booking.client_name).filter(Booking.id == item.booking_id).first()
            if b and b[0]:
                n = first_name(b[0])
                if n and n not in names:
                    names.append(n)
        except Exception:
            db.rollback()
    return names


APOLOGY = {
    "ru": "Извините, пожалуйста, это сообщение пришло вам по ошибке: номер записали неверно. Больше не побеспокоим.",
    "ky": "Кечиресиз, бул билдирүү сизге жаңылыштык менен келди: номер туура эмес жазылып калыптыр. "
          "Мындан ары тынчыңызды албайбыз.",
}


async def _wrong_number(db, agent, user, contact, channel: str, text: str) -> bool:
    if contact is None or channel not in ("whatsapp", "telegram", "instagram", "webchat"):
        return False
    from backend.services import call_policy
    if call_policy.wrong_number(contact):
        return False   # уже извинились; дальше человек пишет сам — обычный разбор (с предупреждением в разборе)
    item = _last_auto_message(db, contact)
    if item is None or not detect_wrong_number(text, _names_used(db, contact, item)):
        return False
    from backend.services import notify_queue
    from backend.services.intimate_guard import _lang, _who, _clip
    call_policy.mark_wrong_number(contact, text)
    db.commit()
    try:
        await notify_queue.send_via(db, user, contact, APOLOGY[_lang(text)], channel, agent=agent)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[INBOUND-GUARD] apology failed: {e}")
    from backend.services.automations import RULE_BY_KEY
    rule = (RULE_BY_KEY.get(item.rule) or {}).get("title") or "Автоматическое сообщение"
    names = _names_used(db, contact, item)
    msg = (f"📵 Сообщение ушло не тому человеку: «{rule}»"
           + (f" для «{names[-1]}»" if names else "") + f" на номер {_who(contact)}.\n"
           f"Человек ответил: «{_clip(text)}».\n"
           "Бот извинился, автоматические сообщения на этот номер больше не уходят. "
           "Исправьте номер клиента в карточке и в записи.")
    from backend.services.intimate_guard import _notify_owner
    await _notify_owner(db, agent, contact, msg)
    logger.info(f"[INBOUND-GUARD] contact {contact.id}: чужой номер («{_clip(text, 60)}»), правило {item.rule}")
    return True


async def check(db, agent, user, contact, channel: str, text: str) -> bool:
    """True — сообщение обработано кодом, разбор моделью не нужен."""
    if contact is None or agent is None:
        return False
    try:
        from backend.services import call_policy, intimate_guard
        hit, said = intimate_guard.match(agent, text), text
        if not hit:
            hit, said = intimate_guard.match_recent(db, agent, contact)
        if hit:
            await intimate_guard.close_chat(db, agent, user, contact, channel, said or text, hit, by="code")
            return True
        # Стоп-слова владельца (любая ниша): бот молча выключается в чате (services/chat_limits.py)
        from backend.services import chat_limits
        stop = chat_limits.stop_matcher(agent)
        if stop is not None:
            word, said = stop(text), text
            if not word:
                word, said = intimate_guard.match_recent(db, agent, contact, check=stop)
            if word:
                await chat_limits.stop_chat(db, agent, user, contact, said or text, word)
                return True
        if await _wrong_number(db, agent, user, contact, channel, text):
            return True
        if call_policy.note_client_message(db, contact, text):
            db.commit()
        # Лимит ответов бота одному клиенту за период (антиспам): исчерпан, а клиент не купил — бот молчит
        until = chat_limits.over_limit(db, agent, contact)
        if until is not None:
            await chat_limits.apply_limit(db, agent, user, contact, until)
            return True
    except Exception as e:  # noqa: BLE001 — проверка не должна мешать ответу клиенту
        logger.warning(f"[INBOUND-GUARD] contact {getattr(contact, 'id', '?')}: {e}", exc_info=True)
        try:
            db.rollback()
        except Exception:
            pass
    return False
