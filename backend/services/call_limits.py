"""
Лимиты звонков агента (03.12.2026, владелец: «чтобы не сливали токены»).

1. Длительность звонка — отдельно для оператора (`agent_configs.call_max_minutes`) и WhatsApp
   (`wa_call_max_minutes`), 0/NULL — без ограничения. За `WRAP_UP_BEFORE_SEC` до предела агент получает
   подсказку `TIME_LIMIT_HINT`: коротко ответить, подвести итог одной фразой, сказать, что администратор
   продолжит, попрощаться и положить трубку (hangup_call с reason time_limit_reached — защита трубки его
   пропускает). Не положил — через `HARD_GRACE_SEC` после предела трубку кладёт код (сторож звонка в
   api/sip_gateway.py, сначала доигрывается очередь звука). Работает на всех движках: GPT-Live, Gemini Live,
   Voksy Voice — сессия регистрирует себя в адаптере (`HandlerSocket.set_wrap_up`).
2. Входящих от одного номера в день (`inbound_calls_per_day`, по Бишкеку, оператор и WhatsApp вместе),
   0/NULL — без ограничения. Считаются звонки, которые агент взял (answered_at). Сверх лимита: оператор —
   трубка сразу, разговор не начинается; WhatsApp — агент не отвечает, звонок идёт на телефон владельца.
"""
from datetime import datetime
from typing import Optional

from backend.core.logging import get_logger

logger = get_logger(__name__)

DURATION_CHOICES = (0, 3, 5, 7, 10, 15, 20, 30)
INBOUND_CHOICES = (0, 1, 2, 3, 5)
WRAP_UP_BEFORE_SEC = 40
HARD_GRACE_SEC = 35
MAX_MINUTES = 120
REJECT_REASON = "daily_limit"

TIME_LIMIT_HINT = (
    "The time for this call is almost over: about half a minute is left. Wrap up now. Answer the current question "
    "in one short sentence, sum up in one sentence what you agreed or what the caller needs, say that the "
    "administrator will continue with them by message or by phone, and say goodbye warmly. You may politely say "
    "that you need to finish now, for example because another call is waiting. Do not start a new topic, a new "
    "question or a new search. After your goodbye, call hangup_call with reason time_limit_reached."
)


def _minutes(value) -> int:
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return min(max(0, n), MAX_MINUTES)


def max_seconds(agent, channel: str) -> int:
    """Предел длительности звонка агента в секундах для линии (phone | whatsapp); 0 — без ограничения."""
    if agent is None:
        return 0
    field = "wa_call_max_minutes" if channel == "whatsapp" else "call_max_minutes"
    return _minutes(getattr(agent, field, None)) * 60


def inbound_per_day(agent) -> int:
    try:
        n = int(getattr(agent, "inbound_calls_per_day", None) or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, n)


def _tail(phone: str) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    return digits[-9:] if len(digits) >= 7 else ""


def inbound_today(db, user_id, caller: str, exclude_id=None, now: Optional[datetime] = None) -> int:
    """Сколько входящих от этого номера агент взял сегодня (по Бишкеку), оператор и WhatsApp вместе."""
    tail = _tail(caller)
    if not tail or user_id is None:
        return 0
    from sqlalchemy import func
    from backend.core.timezone_utils import BISHKEK
    from backend.models.sip_gateway import SipCall
    day_start = (now or datetime.now(BISHKEK)).astimezone(BISHKEK).replace(hour=0, minute=0, second=0, microsecond=0)
    q = (db.query(func.count(SipCall.id))
         .filter(SipCall.user_id == user_id, SipCall.direction == "inbound", SipCall.answered_at.isnot(None),
                 SipCall.created_at >= day_start,
                 func.right(func.regexp_replace(SipCall.caller, r"\D", "", "g"), 9) == tail))
    if exclude_id is not None:
        q = q.filter(SipCall.id != exclude_id)
    try:
        return int(q.scalar() or 0)
    except Exception as e:  # noqa: BLE001 — сбой подсчёта не должен мешать звонку
        db.rollback()
        logger.warning(f"[CALL-LIMITS] inbound count failed: {e}")
        return 0


def inbound_over_limit(db, agent, user_id, caller: str, exclude_id=None) -> Optional[str]:
    """Причина для журнала, если номер уже звонил сегодня столько раз, сколько разрешено; иначе None."""
    limit = inbound_per_day(agent)
    if not limit:
        return None
    done = inbound_today(db, user_id, caller, exclude_id=exclude_id)
    if done < limit:
        return None
    return (f"номер {caller} сегодня уже звонил {done} раз — лимит {limit} в день "
            f"(«Правила общения» агента), агент не берёт трубку")
