"""
Кому агент звонит сам и просьба клиента «не звоните / не пишите» (03.12.2026, салон Тай Сабай).

Владелец: «агент настойчив — пишет „через полчаса созвонимся, как договаривались“, хотя ни о чём не
договаривались, и звонит снова и снова. Агент звонит только один раз: клиент замолчал в переписке на
30 минут — один звонок в WhatsApp. Не взял, отказался — всё, больше не звонит. Только отвечает на
сообщения и входящие звонки». Переписка клиентки 03.12.2026: «Ни о чём мы не договаривались»,
«Это очень не красиво», «Не пишите мне пожалуйста».

1. Настройка агента `agent_configs.call_initiative`:
   * NULL / "agent" — как раньше: агент звонит по своему решению и инструкции владельца;
   * "silence_only" — агент сам звонит только ОДИН раз: клиент замолчал в переписке
     (services/silence_call.py). Не больше одного такого звонка клиенту за SILENCE_REPEAT_DAYS,
     без второго канала (WhatsApp не взял → О! не набираем), без автоповтора после недозвона,
     без «прогрева» перед звонком. Инструменты звонка в разборе звонка и переписки отказывают,
     планировщик отменяет звонок, поставленный агентом раньше, ИИ-управляющий салона не звонит.
   Команда владельца (чат с агентом, голосовой помощник, кнопка «Позвонить» в инбоксе) — звонит:
   владелец знает, зачем.

2. Клиент написал «не пишите мне», «не звоните», «не беспокойте», «жазбаңыз», «чалбаңыз» — код это
   запоминает в карточке (`memory.no_calls_at` / `memory.no_messages_at`), в любом режиме:
   * «не звоните» — агент ему не звонит сам (ни по молчанию, ни по задаче);
   * «не пишите», «не беспокойте», «отпишите» — ни звонков, ни сообщений по инициативе агента
     (напоминания и рассылки очереди, «прогрев», касания ИИ-управляющего) + отказ от рассылок.
   Бот по-прежнему отвечает, если клиент сам напишет. Временное «не звоните сейчас, я на работе» —
   не просьба навсегда. Клиент сам вернулся к переписке позже RESUME_AFTER — запрет снимается.
"""
import re
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from backend.core.logging import get_logger

logger = get_logger(__name__)

MODES = ("agent", "silence_only")
AGENT_SURFACES = ("postcall", "public")
CALL_TOOLS = ("create_agent_task", "trigger_immediate_call", "bulk_schedule_calls")
OWNER_CREATED = ("owner", "owner_chat")

SILENCE_REPEAT_DAYS = 7                 # «клиент замолчал» — не чаще одного звонка клиенту за неделю
RESUME_AFTER = timedelta(hours=12)      # клиент сам написал позже — запрет «не пишите» снят

REASON_SILENCE_ONLY = "владелец разрешил агенту только один автоматический звонок — когда клиент замолчал в переписке"
REASON_CLIENT_ASKED = "клиент просил ему не звонить"


# Ниши, где по умолчанию (настройку не трогали) агент сам звонит только один раз и после записи и
# недозвона клиента не беспокоит (владелец 03.12.2026: «массаж, спа — мимолётные продажи, дожимать нельзя»)
AUTO_SILENCE_NICHES = ("massage_spa",)


def mode_of(agent) -> str:
    v = (getattr(agent, "call_initiative", None) or "").strip()
    if v in MODES:
        return v
    if agent is not None:
        from backend.services.intimate_guard import _owner_niche
        if _owner_niche(agent) in AUTO_SILENCE_NICHES:
            return "silence_only"
    return "agent"


def is_auto_mode(agent) -> bool:
    """Настройку не трогали — действует значение по нише."""
    return not (getattr(agent, "call_initiative", None) or "").strip()


def silence_only(agent) -> bool:
    return agent is not None and mode_of(agent) == "silence_only"


# ───────────────────────────── просьба клиента ─────────────────────────────

def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().replace("ё", "е").split())


_ADV = r"(?:мне\s+|меня\s+|больше\s+|уже\s+|пожалуйста\s+|вообще\s+)*"
_NO_MSG = re.compile(r"\bне\s+(?:надо\s+|нужно\s+)?" + _ADV
                     + r"(?:пиш(?:ите|и|ете)|писать|присылайте|присылать|отправляйте|шлите)\b")
_NO_CALL = re.compile(r"\bне\s+(?:надо\s+|нужно\s+)?" + _ADV
                      + r"(?:звоните|звони|звонить|перезванивайте|перезванивать|набирайте|названивайте)\b"
                      r"|\b(?:хватит|перестаньте|прекратите)\s+" + _ADV + r"(?:звонить|названивать)\b"
                      r"|\bчалба(?:ңыз|гыла|ңызчы|гылачы|й\s+эле\s+коюңуз)\b")
_NO_BOTH = re.compile(r"\bне\s+(?:надо\s+|нужно\s+)?" + _ADV + r"(?:беспокой(?:те)?|беспокоить|тревожь(?:те)?|тревожить)\b"
                      r"|\b(?:хватит|перестаньте|прекратите)\s+" + _ADV + r"(?:писать|беспокоить|спамить)\b"
                      r"|\bотпиш(?:ите|и)\b|\b(?:удалите|уберите)\s+(?:мой\s+номер|меня|номер)\b"
                      r"|\bтынчымды\s+ал(?:ба|баңыз|багыла|баңызчы)\b"
                      r"|\bжазба(?:ңыз|гыла|ңызчы|гылачы)\b|\bкабар\s+жибер(?:бе|беңиз|бегиле)\b")
# «больше/никогда/вообще» — просьба навсегда, даже если рядом «сейчас»
_FOREVER = re.compile(r"\b(?:больше|никогда|вообще|навсегда|эч\s+качан|мындан\s+ары)\b")
# «не звоните сейчас, я на работе» — просьба на время, не запрет
_TEMP = re.compile(r"\b(?:сейчас|пока|сегодня|позже|потом|вечером|утром|днем|завтра|через|после|до\s+\d|"
                   r"на\s+работе|занят|занята|за\s+рулем|на\s+встрече|азыр|кийин|эртең|кечинде|жумуштамын)\b")
# «не пишите в Telegram, пишите в WhatsApp» — просьба о канале, а не «оставьте в покое»
_REDIRECT = re.compile(r"\b(?:лучше\s+|только\s+)?(?:пишите|напишите|звоните|позвоните)\s+(?:мне\s+)?(?:в|на|по)\s+")


def detect_stop(text: str) -> Optional[str]:
    """Просьба клиента: 'calls' — не звонить, 'all' — не звонить и не писать, None — нет просьбы."""
    t = _norm(text)
    if not t:
        return None
    forever = bool(_FOREVER.search(t))
    if not forever and (_TEMP.search(t) or "?" in t):
        return None          # «не звоните сейчас», «почему не пишите?» — не запрет
    if _NO_BOTH.search(t):
        return "all"
    no_msg = bool(_NO_MSG.search(t))
    no_call = bool(_NO_CALL.search(t))
    if (no_msg or no_call) and _REDIRECT.search(t) and not forever:
        return "calls" if no_call else None   # просит другой канал
    if no_msg:
        return "all"         # «не пишите мне» — звонить тем более нельзя
    if no_call:
        return "calls"
    return None


def _mem(contact) -> dict:
    m = getattr(contact, "memory", None)
    return m if isinstance(m, dict) else {}


def asked_no_calls(contact) -> bool:
    m = _mem(contact)
    return bool(m.get("no_calls_at") or m.get("no_messages_at"))


def asked_no_messages(contact) -> bool:
    return bool(_mem(contact).get("no_messages_at"))


def note_client_message(db, contact, text: str, now: Optional[datetime] = None) -> Optional[str]:
    """
    Входящее сообщение клиента (до разбора): просьба «не звоните / не пишите» → флаг в карточке
    (без commit); клиент сам написал позже RESUME_AFTER после такой просьбы — флаги сняты.
    Возвращает 'calls' / 'all' / 'resumed' / None.
    """
    if contact is None:
        return None
    from sqlalchemy.orm.attributes import flag_modified
    now = now or datetime.utcnow()
    kind = detect_stop(text)
    mem = dict(_mem(contact))
    if kind:
        stamp = now.replace(microsecond=0).isoformat()
        mem["no_calls_at"] = mem.get("no_calls_at") or stamp
        if kind == "all":
            mem["no_messages_at"] = mem.get("no_messages_at") or stamp
            if getattr(contact, "marketing_opt_out_at", None) is None:
                contact.marketing_opt_out_at = now
        contact.memory = mem
        flag_modified(contact, "memory")
        # Звонок, который агент поставил раньше, не наберём (его отменит и планировщик — страховка)
        _cancel_agent_calls(db, contact)
        logger.info(f"[CALL-POLICY] contact {contact.id}: клиент просит не {'звонить' if kind == 'calls' else 'писать и звонить'}")
        return kind
    stamps = [mem.get("no_calls_at"), mem.get("no_messages_at")]
    stamps = [s for s in stamps if s]
    if stamps:
        try:
            latest = max(datetime.fromisoformat(str(s)) for s in stamps)
        except ValueError:
            latest = None
        if latest is not None and now - latest >= RESUME_AFTER:
            mem.pop("no_calls_at", None)
            mem.pop("no_messages_at", None)
            contact.memory = mem
            flag_modified(contact, "memory")
            logger.info(f"[CALL-POLICY] contact {contact.id}: клиент снова написал сам — запрет снят")
            return "resumed"
    return None


def _cancel_agent_calls(db, contact) -> int:
    """Отменить звонки, поставленные агентом этому клиенту (кроме команды владельца). Без commit."""
    try:
        from backend.models.task import Task, TaskStatus
        rows = db.query(Task).filter(
            Task.agent_contact_id == contact.id, Task.status == TaskStatus.SCHEDULED,
            Task.channel.in_(("call", "telegram")),
        ).all()
        n = 0
        for t in rows:
            if (getattr(t, "created_by", None) or "") in OWNER_CREATED:
                continue
            t.status = TaskStatus.CANCELLED
            t.call_result = '{"error": "client_asked_no_contact"}'
            n += 1
        return n
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[CALL-POLICY] cancel tasks for {contact.id}: {e}")
        return 0


# ───────────────────────────── проверки ─────────────────────────────

SILENCE_ONLY_REFUSAL = (
    "Владелец настроил: агент сам по своему решению клиентам не звонит. Звонок бывает только один раз: "
    "клиент замолчал в переписке (его ставит система) или клиент САМ попросил позвонить, согласился на созвон "
    "или назвал время. Сейчас клиент об этом не просил — звонок не ставь и не обещай перезвонить. Попросит "
    "или назовёт время — тогда поставь. Если он всё-таки просил, а система этого не узнала, — передай "
    "администратору (notify_owner_handoff, reason requested_human) и скажи, что с ним свяжутся."
)
CLIENT_ASKED_MARK = "[клиент сам попросил звонок]"
NO_CALLS_REFUSAL = (
    "Клиент просил ему не звонить — звонок не ставим. Если он сам пишет, ответь в переписке. "
    "Не предлагай созвон."
)


def can_initiate_call(agent, contact) -> Tuple[bool, str]:
    """(может ли агент САМ решить позвонить клиенту по настройке и просьбе клиента, причина)."""
    if contact is not None and asked_no_calls(contact):
        return False, REASON_CLIENT_ASKED
    if silence_only(agent):
        return False, REASON_SILENCE_ONLY
    return True, ""


LATER_MESSAGE_REFUSAL = (
    "Владелец настроил: бот сам клиенту позже не пишет — только отвечает на его сообщения. Не ставь "
    "отложенное сообщение и не обещай написать позже."
)
MISSED_CALL_SEND_REFUSAL = (
    "Клиент не взял трубку. По настройке владельца после недозвона клиенту ничего не пишем и больше не "
    "звоним — ждём, пока он сам напишет. Ничего не отправляй."
)


def _voice_outbound_missed(context: dict) -> bool:
    """Разбор исходящего звонка, на который клиент не ответил."""
    from backend.services.agent_orchestrator import MESSAGE_DIRECTIONS
    direction = (context.get("call_direction") or "outbound").lower()
    if direction in MESSAGE_DIRECTIONS or "inbound" in direction:
        return False
    status = context.get("call_status")
    return status is not None and str(status).lower() != "answered"


def tool_refusal(tool_name: str, tool_args: dict, context: dict, db) -> Optional[str]:
    """Отказ инструменту в разборе звонка/переписки и в приёме заявок (не в чате владельца): звонок,
    отложенное сообщение, сообщение клиенту после недозвона."""
    if context.get("surface") not in AGENT_SURFACES:
        return None
    from backend.services.agent_mode import SEND_TOOLS
    if tool_name not in CALL_TOOLS and tool_name != "schedule_telegram_message" and tool_name not in SEND_TOOLS:
        return None
    try:
        agent = context.get("agent_config")
        if agent is None:
            from backend.models.agent_config import AgentConfig
            agent = db.query(AgentConfig).filter(AgentConfig.id == context.get("agent_config_id")).first()
        if tool_name in SEND_TOOLS:
            return MISSED_CALL_SEND_REFUSAL if silence_only(agent) and _voice_outbound_missed(context) else None
        if tool_name == "schedule_telegram_message":
            return LATER_MESSAGE_REFUSAL if silence_only(agent) else None
        if tool_name == "bulk_schedule_calls":
            return SILENCE_ONLY_REFUSAL if silence_only(agent) else None
        contact = None
        cid = (tool_args or {}).get("agent_contact_id") or context.get("current_contact_id")
        if cid:
            from backend.models.agent_contact import AgentContact
            contact = db.query(AgentContact).filter(
                AgentContact.id == cid, AgentContact.user_id == context.get("user_id")).first()
        ok, reason = can_initiate_call(agent, contact)
        if ok:
            return None
        if reason == REASON_CLIENT_ASKED:
            return NO_CALLS_REFUSAL
        # «Только один звонок»: звонок по просьбе клиента можно (клиент сам попросил, согласился, назвал время)
        if contact is not None and str(contact.id) == str(context.get("current_contact_id") or contact.id):
            req = client_call_request(db, context, contact)
            if req.get("asked") and isinstance(tool_args, dict):
                mark_client_asked(tool_args, req)
                logger.info(f"[CALL-POLICY] contact {contact.id}: звонок по просьбе клиента "
                            f"«{(req.get('text') or '')[:80]}»")
                return None
        return SILENCE_ONLY_REFUSAL
    except Exception as e:  # noqa: BLE001 — проверка не должна ронять разбор
        logger.warning(f"[CALL-POLICY] check failed for {tool_name}: {e}")
        return None


def client_call_request(db, context: dict, contact) -> dict:
    """Клиент сам попросил звонок? Переписка (событие сообщения) или стенограмма разобранного звонка."""
    from backend.services import chat_conscience
    try:
        from backend.services.agent_orchestrator import MESSAGE_DIRECTIONS
        direction = (context.get("call_direction") or "").lower()
        if direction in MESSAGE_DIRECTIONS:
            from backend.services.agent_tools import _client_threads
            rows = list(_client_threads(db, contact.id))
            try:
                from backend.services import webchat_service
                rows.extend(webchat_service.get_thread(db, contact.id, limit=20) or [])
            except Exception:
                db.rollback()
            rows.sort(key=lambda m: (_naive_ts(getattr(m, "sent_at", None) or getattr(m, "created_at", None))
                                     or datetime.min))
            return chat_conscience.call_request(rows)
        if (context.get("call_status") or "answered").lower() != "answered":
            return chat_conscience.call_turn("")
        return chat_conscience.call_request_in_transcript(context.get("transcript") or "")
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[CALL-POLICY] client call request check failed: {e}")
        try:
            db.rollback()
        except Exception:
            pass
        return chat_conscience.call_turn("")


def _naive_ts(dt):
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def mark_client_asked(tool_args: dict, req: dict) -> None:
    """Пометка в задаче: звонок попросил сам клиент — планировщик его наберёт и при «только один звонок»."""
    notes = str(tool_args.get("notes") or "")
    if CLIENT_ASKED_MARK in notes:
        return
    said = " ".join(str(req.get("text") or "").split())[:200]
    head = f"{CLIENT_ASKED_MARK} Клиент: «{said}»." if said else CLIENT_ASKED_MARK
    tool_args["notes"] = f"{head}\n{notes}".strip()


def is_client_asked_task(task) -> bool:
    return task is not None and CLIENT_ASKED_MARK in (getattr(task, "description", "") or "")


def no_followups(agent) -> bool:
    """Бот сам не «дожимает» (касания воронки, оживление замолчавших, понедельничный подогрев):
    «только один звонок» или салон Voksy Beauty — там продажи мимолётные (владелец 03.12.2026)."""
    if agent is None:
        return False
    if silence_only(agent):
        return True
    try:
        from sqlalchemy.orm import object_session
        from backend.models.user import User
        from backend.services import plan_catalog
        s = object_session(agent)
        user = s.query(User).filter(User.id == agent.user_id).first() if s is not None else None
        return bool(user is not None and plan_catalog.is_beauty_user(user))
    except Exception:
        return False


def has_booking_soon(db, contact, days_back: int = 3) -> bool:
    """У клиента есть запись впереди или визит за последние дни — он записан, его не «оживляем»."""
    if contact is None or db is None or getattr(contact, "id", None) is None:
        return False
    try:
        from backend.models.booking import Booking, ACTIVE_STATUSES
        since = datetime.now(timezone.utc) - timedelta(days=days_back)
        return db.query(Booking.id).filter(
            Booking.contact_id == contact.id, Booking.status.in_(list(ACTIVE_STATUSES)),
            Booking.start_at >= since).first() is not None
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass
        return False


def task_block_reason(task, agent, contact) -> Optional[str]:
    """Планировщик: задачу агента не исполнять? 'client_asked' / 'calls_off' / None.
    Команды владельца и напоминания владельцу (channel owner) не трогаем."""
    channel = (getattr(task, "channel", None) or "call")
    if channel == "owner" or (getattr(task, "created_by", None) or "") in OWNER_CREATED:
        return None
    if channel == "telegram":
        return "client_asked" if contact is not None and asked_no_messages(contact) else None
    if contact is not None and asked_no_calls(contact):
        return "client_asked"
    if silence_only(agent):
        from backend.services import silence_call
        if not (silence_call.is_silence_task(task) or is_client_asked_task(task)):
            return "calls_off"
        if (getattr(task, "call_route", None) or "") in ("o_fallback", "wa_fallback"):
            return "calls_off"          # один звонок: второй канал после недозвона не набираем
    return None


def is_system_task(task) -> bool:
    """Звонок поставила система, а не договорённость с клиентом: «замолчал», повтор после недозвона,
    второй канал, ИИ-управляющий."""
    from backend.services import silence_call
    desc = getattr(task, "description", "") or ""
    title = getattr(task, "title", "") or ""
    return (silence_call.is_silence_task(task)
            or "Поставлено системой" in desc
            or (getattr(task, "call_route", None) or "") in ("o_fallback", "wa_fallback")
            or title.startswith("ИИ-управляющий") or "[ИИ-управляющий]" in desc)


def warmup_allowed(task, agent, contact) -> bool:
    """Сообщение «через полчаса созвонимся» перед звонком: только когда звонок — договорённость с клиентом."""
    if silence_only(agent):
        return False
    if contact is not None and (asked_no_calls(contact) or asked_no_messages(contact)):
        return False
    return not is_system_task(task)


# ───────────────────────────── чужой номер ─────────────────────────────
# 03.12.2026: «Спасибо, что пришли к нам, Алина! Оцените визит…» ушло человеку, который у салона не был:
# «Здравствуйте, я не Алина». Флаг ставит services/inbound_guard.py; очередь отправок такому номеру не пишет.

def wrong_number(contact) -> bool:
    return bool(_mem(contact).get("wrong_number_at"))


def mark_wrong_number(contact, text: str = "", now: Optional[datetime] = None) -> None:
    from sqlalchemy.orm.attributes import flag_modified
    mem = dict(_mem(contact))
    mem["wrong_number_at"] = (now or datetime.utcnow()).replace(microsecond=0).isoformat()
    mem["wrong_number_text"] = " ".join(str(text or "").split())[:200]
    contact.memory = mem
    flag_modified(contact, "memory")
    note = f"[{(now or datetime.utcnow()).strftime('%d.%m.%Y')}] Номер чужой: на автоматическое сообщение ответили «{mem['wrong_number_text'][:120]}»"
    contact.notes = f"{contact.notes}\n{note}" if (contact.notes or "").strip() else note


def situation_hint(contact) -> str:
    """Строка в разбор переписки: что клиент просил / чей это номер (пусто — ничего)."""
    if contact is None:
        return ""
    lines = []
    if wrong_number(contact):
        lines.append("- ВНИМАНИЕ: номер в карточке, похоже, чужой — на наше автоматическое сообщение ответили «"
                     + str(_mem(contact).get("wrong_number_text") or "")[:120] + "». Не называй человека именем "
                     "из карточки и не говори о чужих записях. Он сам о чём-то спрашивает — ответь как новому клиенту.")
    if asked_no_messages(contact):
        lines.append("- Клиент просил ему не писать. Сам ему не пиши и не предлагай созвон. Если он сейчас написал"
                     " сам — ответь коротко только на его сообщение.")
    elif asked_no_calls(contact):
        lines.append("- Клиент просил ему не звонить. Не предлагай созвон и не ставь звонок.")
    return ("\n" + "\n".join(lines)) if lines else ""
