"""
Повторный звонок после недозвона — страховка в коде (аудит 11.11.2026).

Раньше после недозвона следующий звонок ставила только модель разбора (create_agent_task). Если она
его не поставила (отправила сообщение «не дозвонились» и всё, ошиблась во времени, разбор упал),
клиент выпадал навсегда: в CRM «В работе», а звонить ему больше некому.

Теперь после разбора ИСХОДЯЩЕГО звонка без ответа, если у клиента нет запланированного звонка:
  1-й недозвон → завтра в начале окна звонков + 1 ч;
  2-й подряд   → послезавтра во второй половине дня (другое время суток — выше шанс дозвониться);
  3-й подряд   → больше не звоним, в карточке «Не дозвонились 3 раза — ждём, когда клиент выйдет на связь».
Задача ставится через fn_create_agent_task — со всеми его проверками (окно звонков, лимиты, «не звонить»,
замена прежних задач). Клиент написал или ответил — счёт заново (считается от последнего разговора).
Только режим full (Profi): Старт звонить первым не может.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend.core.logging import get_logger

logger = get_logger(__name__)

MAX_NO_ANSWER_STREAK = 3


def no_answer_streak(db, contact_id) -> int:
    """Сколько исходящих звонков подряд без ответа (с последнего разговора)."""
    from backend.models.agent_call import AgentCall
    rows = (db.query(AgentCall.status, AgentCall.direction)
            .filter(AgentCall.agent_contact_id == contact_id,
                    AgentCall.status.in_(("answered", "no_answer")))
            .order_by(AgentCall.created_at.desc()).limit(10).all())
    streak = 0
    for status, direction in rows:
        d = (direction or "outbound").lower()
        if d in ("followup_outbound", "telegram_outbound"):
            continue  # наши сообщения — не ответ клиента и не попытка дозвона
        if status == "answered":
            break  # разговор по телефону или клиент написал сам — счёт с нуля
        if d == "outbound":
            streak += 1
    return streak


def _has_scheduled_call(db, contact_id) -> bool:
    from backend.models.task import Task, TaskStatus
    return db.query(Task.id).filter(
        Task.agent_contact_id == contact_id,
        Task.status == TaskStatus.SCHEDULED,
        Task.channel == "call",
    ).first() is not None


def _retry_time(agent_config, streak: int, now_utc: datetime) -> datetime:
    from backend.core.timezone_utils import BISHKEK
    from backend.services.agent_tools import call_window, CALL_WINDOW_START_HOUR, CALL_WINDOW_END_HOUR
    window = call_window(agent_config) or (CALL_WINDOW_START_HOUR, CALL_WINDOW_END_HOUR)
    start, end = window
    today = now_utc.astimezone(BISHKEK).date()
    if streak <= 1:
        day, hour = today + timedelta(days=1), min(start + 1, end - 1)
    else:
        day, hour = today + timedelta(days=2), max(start, min(16, end - 2))
    local = datetime(day.year, day.month, day.day, hour, 7, tzinfo=BISHKEK)
    return local.astimezone(timezone.utc)


CHANNEL_SWITCH_DELAY = timedelta(minutes=2)
CHANNEL_SWITCH_FRESH = timedelta(minutes=40)


def _last_outbound(db, contact_id):
    """Последний исходящий звонок клиента: (SipCall, Task) или (None, None)."""
    from backend.models.sip_gateway import SipCall
    from backend.models.task import Task
    row = (db.query(SipCall, Task).join(Task, Task.id == SipCall.task_id)
           .filter(Task.agent_contact_id == contact_id, SipCall.direction == "outbound")
           .order_by(SipCall.created_at.desc()).first())
    return row if row else (None, None)


def _switch_channel(db, agent_config, agent_contact, user) -> Optional[dict]:
    """
    Недозвон по первому каналу → сразу звонок по второму (решение владельца 30.11.2026):
      новые клиенты (wa_first): WhatsApp не взял → обычный звонок на номер О!, если он О!;
      обзвон базы (o_first): О! не взял → звонок в WhatsApp, если клиент писал или звонил агенту.
    Тот же заход: окно и анти-долбёж не переносят (планировщик пропускает *_fallback). Задача ставится
    напрямую, без проверки «недозвон сегодня» — это продолжение той же попытки, а не новый звонок.
    """
    from backend.models.sip_gateway import is_o_number, normalize_sip_number
    from backend.models.task import Task, TaskStatus
    from backend.services import wa_call_service
    from backend.services.agent_contact_phones import dial_number
    from backend.services.agent_tools import assistant_task_kwargs
    call, task = _last_outbound(db, agent_contact.id)
    if call is None or call.answered_at is not None:
        return None
    created = call.created_at
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if created is None or datetime.now(timezone.utc) - created > CHANNEL_SWITCH_FRESH:
        return None
    route = (getattr(task, "call_route", None) or "wa_first").lower()
    was_whatsapp = (call.call_metadata or {}).get("channel") == "whatsapp"
    new_route = None
    if route == "wa_first" and was_whatsapp:
        if is_o_number(normalize_sip_number(dial_number(agent_contact) or "")):
            from backend.services.sip_gateway_service import SipGatewayService
            if SipGatewayService.outbound_number_for_user(db, user.id, None):
                new_route, label = "o_fallback", "номер О!"
    elif route == "o_first" and not was_whatsapp:
        channel, _, _ = wa_call_service.choose_outbound_channel(db, agent_contact.agent_config_id,
                                                               agent_contact, route="wa_fallback")
        if channel == "whatsapp":
            new_route, label = "wa_fallback", "WhatsApp"
    if new_route is None:
        return None
    when = datetime.now(timezone.utc) + CHANNEL_SWITCH_DELAY
    fallback = Task(
        is_agent_task=True, agent_contact_id=agent_contact.id, user_id=user.id, contact_id=None,
        status=TaskStatus.SCHEDULED, scheduled_time=when,
        title=f"Звонок на {label}: по первому каналу не взяли",
        description=(task.description if task is not None else "") or "",
        call_route=new_route, created_by=getattr(task, "created_by", None),
        **assistant_task_kwargs(agent_config),
    )
    db.add(fallback)
    db.commit()
    logger.info(f"[CALL-RETRY] contact {agent_contact.id}: не взяли ({'WhatsApp' if was_whatsapp else 'О!'}) — "
                f"сразу звонок через {label}, задача {fallback.id}")
    return {"ok": True, "task_id": str(fallback.id), "channel_switch": new_route}


async def ensure_retry_after_no_answer(db, agent_config, agent_contact, user, transcript: str = "",
                                       now_utc: Optional[datetime] = None) -> Optional[dict]:
    """Вызывается после разбора исходящего звонка без ответа. Возвращает результат постановки или None."""
    try:
        if "номер не существует" in (transcript or ""):
            return None  # неверный номер: повтор бесполезен, разбор сказал владельцу
        if user is None or user.agent_mode() != "full":
            return None
        from backend.core.pipeline_stages import _TERMINAL_KEYS, get_agent_stages
        closed = {s["key"] for s in get_agent_stages(agent_config) if s.get("kind") in ("won", "lost")} | set(_TERMINAL_KEYS)
        if agent_contact.status in closed:
            return None
        from backend.services import call_policy, silence_call
        if call_policy.silence_only(agent_config) or call_policy.asked_no_calls(agent_contact):
            # «Агент звонит только один раз» (03.12.2026): ни второго канала, ни повтора. Не взяли звонок
            # «клиент замолчал» или звонок по просьбе клиента — этап «Не ответили» и владельцу; дальше ждём.
            _, last_task = _last_outbound(db, agent_contact.id)
            if ((silence_call.is_silence_task(last_task) or call_policy.is_client_asked_task(last_task))
                    and not call_policy.asked_no_calls(agent_contact)):
                await silence_call.after_missed(db, agent_config, agent_contact, last_task)
                return {"ok": False, "reason": "silence_owner_notified"}
            return {"ok": False, "reason": "calls_off"}
        if _has_scheduled_call(db, agent_contact.id):
            return None  # модель уже поставила звонок (или клиент назвал время)
        switched = _switch_channel(db, agent_config, agent_contact, user)
        if switched is not None:
            return switched  # недозвон по первому каналу — сразу второй (WhatsApp ↔ О!)
        _, last_task = _last_outbound(db, agent_contact.id)
        if silence_call.is_silence_task(last_task):
            # «клиент замолчал в переписке»: не взял ни по одному каналу — владельцу, без автоповторов
            await silence_call.after_missed(db, agent_config, agent_contact, last_task)
            return {"ok": False, "reason": "silence_owner_notified"}
        streak = no_answer_streak(db, agent_contact.id)
        if streak >= MAX_NO_ANSWER_STREAK:
            agent_contact.next_step_text = (f"Не дозвонились {streak} раза подряд — ждём, когда клиент "
                                            "выйдет на связь (напишет или перезвонит)")
            agent_contact.next_step_at = None
            db.commit()
            logger.info(f"[CALL-RETRY] contact {agent_contact.id}: {streak} недозвона подряд — повторов больше нет")
            return {"ok": False, "reason": "max_attempts", "streak": streak}
        now_utc = now_utc or datetime.now(timezone.utc)
        when = _retry_time(agent_config, streak, now_utc)
        from backend.services.agent_tools import fn_create_agent_task
        result = await fn_create_agent_task(
            {
                "agent_contact_id": str(agent_contact.id),
                "scheduled_at": when.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "title": f"Повторный звонок (недозвон {streak} из {MAX_NO_ANSWER_STREAK})",
                "notes": "Поставлено системой: после недозвона следующий звонок не был запланирован.",
            },
            str(user.id), str(agent_config.id), db, channel="call",
        )
        logger.info(f"[CALL-RETRY] contact {agent_contact.id}: недозвон {streak} — повтор "
                    f"{when.isoformat()} → {result.get('ok')} {result.get('error') or ''}")
        return result
    except Exception as e:  # noqa: BLE001 — страховка не должна ронять разбор
        logger.warning(f"[CALL-RETRY] contact {getattr(agent_contact, 'id', '?')}: {e}")
        try:
            db.rollback()
        except Exception:
            pass
        return None
