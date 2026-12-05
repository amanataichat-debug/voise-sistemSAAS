"""
Сервис собственной SIP-телефонии (шлюз Asterisk + мост, см. infra/sip-gateway/README.md).

Отвечает за работу с БД вокруг звонков через шлюз:
  * поиск номера → пользователь/ассистент;
  * постановка исходящих в очередь и атомарный «захват» очереди тем воркером,
    который держит управляющий сокет шлюза (SELECT ... FOR UPDATE SKIP LOCKED);
  * применение событий моста (started / answered / ended / failed) к sip_calls,
    tasks и agent_calls;
  * пост-обработка диалогов: проставить номер и направление в conversations,
    чтобы CRM-контакт и PostCall-оркестратор нашли транскрипт.
"""

import re
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.core.config import settings
from backend.core.logging import get_logger
from backend.models.sip_gateway import (
    SipPhoneNumber,
    SipCall,
    SipCallStatus,
    SIP_SUPPORTED_ASSISTANT_TYPES,
    normalize_sip_number,
    is_o_number,
    O_MOBILE_PREFIXES,
)
from backend.models.assistant import AssistantConfig
from backend.models.gemini_assistant import GeminiAssistantConfig, GeminiConversation
from backend.models.fish_assistant import FishAssistantConfig, FishConversation
from backend.models.eleven_assistant import ElevenAssistantConfig, ElevenConversation
from backend.models.agent_config import AgentConfig
from backend.models.conversation import Conversation
from backend.models.task import Task, TaskStatus
from backend.models.agent_call import AgentCall
from backend.models.agent_contact import AgentContact

logger = get_logger(__name__)


# ---------------------------------------------------------------- приветствие по времени и имени
# Владелец 27.10.2026: «добрый вечер, Айбек!» звучит как живой менеджер, «Здравствуйте» в 21:00 — как робот.
BISHKEK_OFFSET = timedelta(hours=6)
_DAYPART_RU = {"morning": "Доброе утро", "day": "Добрый день", "evening": "Добрый вечер"}
_DAYPART_WORD = {"morning": "утро", "day": "день", "evening": "вечер", "night": "ночь"}
_WEEKDAYS_RU = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
# Только приветствие в САМОМ начале фразы владельца — остальной текст не трогаем
_RU_HELLO_RE = re.compile(r"^\s*(здравствуйте|добрый\s+(?:день|вечер)|доброе\s+утро|доброго\s+времени\s+суток|"
                          r"приветствую(?:\s+вас)?)(?=[\s!.,]|$)", re.IGNORECASE)
_KY_HELLO_RE = re.compile(r"^\s*(саламатсызбы|ассалому\s+алейкум|салам)(?=[\s!.,]|$)", re.IGNORECASE)
_NAME_RE = re.compile(r"^[A-Za-zА-Яа-яЁёҢңӨөҮү][A-Za-zА-Яа-яЁёҢңӨөҮү\-]{1,19}$")
_NOT_A_NAME = ("клиент", "client", "контакт", "неизвест", "без имени", "тест", "менеджер", "компания", "ооо", "ип ")


def bishkek_now() -> datetime:
    return datetime.utcnow() + BISHKEK_OFFSET


def day_part(hour: int) -> str:
    if 5 <= hour < 11:
        return "morning"
    if 11 <= hour < 17:
        return "day"
    if 17 <= hour < 23:
        return "evening"
    return "night"


def first_name(name: Optional[str]) -> str:
    """Имя для обращения: первое слово карточки, если оно похоже на имя (не «Клиент 0700…», не компания)."""
    n = " ".join((name or "").split())
    if not n or any(bad in n.lower() + " " for bad in _NOT_A_NAME):
        return ""
    word = n.split(" ")[0].strip(",.")
    if not _NAME_RE.match(word):
        return ""
    # Ник из мессенджера («VeTeR», «aIBEK», «ANVAR») — не имя: звонок 07.11.2026 начался с «Добрый день, VeTeR»
    if any(any(ch.isupper() for ch in part[1:]) for part in word.split("-")):
        return ""
    return word


# Латинское имя из мессенджера («Nurlan», «Aibek») голосовая модель читает в приветствии с английским акцентом
# (звонок c3847245, 23.11.2026: «Добрый день, Nurlan!»). Для РЕЧИ переводим его в кириллицу по правилам
# кыргызских и русских имён; в сообщениях имя остаётся как его написал клиент.
_LAT_DIGRAPHS = (("shch", "щ"), ("sh", "ш"), ("ch", "ч"), ("zh", "ж"), ("kh", "х"), ("ts", "ц"),
                 ("ya", "я"), ("yu", "ю"), ("yo", "ё"), ("ye", "е"), ("ee", "ээ"), ("ia", "ия"), ("iu", "ию"))
_LAT_SINGLE = {"a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х", "i": "и",
               "j": "ж", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п", "q": "к", "r": "р",
               "s": "с", "t": "т", "u": "у", "v": "в", "w": "в", "x": "кс", "y": "ы", "z": "з"}
_LAT_VOWELS = set("aeiouy")


def _translit_part(part: str) -> str:
    low, out, i = part.lower(), [], 0
    while i < len(low):
        prev = low[i - 1] if i else ""
        for lat, cyr in _LAT_DIGRAPHS:
            # «ia/iu» после гласной — это «йа»: Aiana → Айана, а не Аияна
            if low.startswith(lat, i) and not (lat[0] == "i" and prev in _LAT_VOWELS):
                out.append(cyr)
                i += len(lat)
                break
        else:
            ch = low[i]
            if ch in "iy" and prev in _LAT_VOWELS:
                out.append("й")  # Aibek → Айбек, Aiday → Айдай, Kairat → Кайрат
            elif ch == "e" and (not prev or prev in _LAT_VOWELS):
                out.append("э")  # Emil → Эмил, Aelita → Аэлита
            else:
                out.append(_LAT_SINGLE.get(ch, ch))
            i += 1
    s = "".join(out)
    return s[:1].upper() + s[1:]


def spoken_name(name: str) -> str:
    """Имя для произношения голосом: латиница → кириллица («Nurlan» → «Нурлан»), остальное как есть."""
    n = (name or "").strip()
    if not n or not re.fullmatch(r"[A-Za-z\-]+", n):
        return n
    return "-".join(_translit_part(p) for p in n.split("-"))


def personalize_greeting(greeting: str, name: str = "", now: Optional[datetime] = None) -> str:
    """
    «Здравствуйте. Чем могу помочь?» → «Добрый вечер, Айбек. Чем могу помочь?» (время — Бишкек).
    Меняем только приветственное слово в начале фразы: ночью (23–5) остаётся «Здравствуйте»,
    кыргызское «Саламатсызбы» не меняем, только добавляем имя. Имя, уже стоящее во фразе, не дублируем.
    Фраза без приветствия в начале остаётся как есть.
    """
    g = " ".join((greeting or "").split())
    if not g:
        return greeting
    now = now or bishkek_now()
    m = _RU_HELLO_RE.match(g)
    if m:
        hello = _DAYPART_RU.get(day_part(now.hour), "Здравствуйте")
    else:
        m = _KY_HELLO_RE.match(g)
        if not m:
            return g
        hello = m.group(1)
    rest = g[m.end(1):]
    if name and name.lower() not in g.lower():
        hello = f"{hello}, {name}"
    return f"{hello}{rest}"

# Причины отказа, при которых исходящий имеет смысл повторить позже.
# ВАЖНО (баг B1, долбёж): сюда входят ТОЛЬКО причины «наша сторона, звонок до
# клиента не дошёл» (канал/AMI/транк недоступны). "congestion" УБРАН намеренно:
# оператор возвращает его и при СБРОСЕ клиентом, и при выключенном телефоне
# (AMI Reason 8) — повтор таких звонков = долбёж и риск блокировки номера.
# Сброс / занято / нет ответа / congestion НЕ повторяем: один звонок, дальше
# агент пишет клиенту в мессенджер (см. промпт PostCall).
RETRYABLE_FAIL_REASONS = {"channel_limit", "ami_unavailable", "ami_error", "trunk_unavailable"}
MAX_ORIGINATE_ATTEMPTS = 2
RETRY_DELAY_SECONDS = 120

# Сброс клиентом оператор O! отдаёт как AMI Reason=0, тем же кодом, что «транк
# недоступен» (живой лог моста 21.10: отказ через 10–30 с после начала набора, и
# звонок шёл клиенту 4 раза: второй сервер оператора + повтор бэкенда). Мост ≥1.3
# сам различает и шлёт "rejected" вместе с dial_seconds/ringing; для старого моста
# (без dial_seconds) долгий отказ считаем сбросом: настоящая недоступность транка
# отвечает сразу.
OLD_BRIDGE_REJECT_AFTER = timedelta(seconds=8)
CALLEE_FAIL_REASONS = {"busy", "no_answer", "rejected", "unreachable"}

# Жёсткий анти-долбёж (карта, баг B1): минимальный интервал между исходящими на
# ОДИН номер. Это последний рубеж — через queue_outbound_call проходят ВСЕ пути
# (планировщик, немедленный звонок, CRM, ручной), и он НЕ зависит от
# last_called_at (тот обновляется только после PostCall и отстаёт, из-за чего
# быстрый цикл повторов проскакивал). Защищает номер оператора от блокировки.
OUTBOUND_MIN_GAP_PER_NUMBER = timedelta(minutes=30)


def _utcnow() -> datetime:
    return datetime.utcnow()


def _parse_uuid(value: Any) -> Optional[uuid.UUID]:
    try:
        return uuid.UUID(str(value)) if value else None
    except (ValueError, TypeError):
        return None


class SipGatewayService:
    # ------------------------------------------------------------------ numbers
    @staticmethod
    def find_number(db: Session, did: str) -> Optional[SipPhoneNumber]:
        """Найти активный номер по набранному DID в любом формате (полный, с +, без кода страны)."""
        digits = normalize_sip_number(did)
        if len(digits) < 6:
            return None
        record = db.query(SipPhoneNumber).filter(
            SipPhoneNumber.phone_number == digits,
            SipPhoneNumber.is_active == True,  # noqa: E712
        ).first()
        if record:
            return record
        suffix = digits[-9:]
        return db.query(SipPhoneNumber).filter(
            SipPhoneNumber.phone_number.like(f"%{suffix}"),
            SipPhoneNumber.is_active == True,  # noqa: E712
        ).first()

    @staticmethod
    def outbound_number_for_user(db: Session, user_id: uuid.UUID, preferred: Optional[str] = None) -> Optional[SipPhoneNumber]:
        """Выбрать номер пользователя для caller ID исходящего звонка."""
        query = db.query(SipPhoneNumber).filter(
            SipPhoneNumber.user_id == user_id,
            SipPhoneNumber.is_active == True,  # noqa: E712
            SipPhoneNumber.allow_outbound == True,  # noqa: E712
        )
        if preferred:
            digits = normalize_sip_number(preferred)
            record = query.filter(SipPhoneNumber.phone_number == digits).first()
            if record:
                return record
        return query.order_by(SipPhoneNumber.created_at.asc()).first()

    @staticmethod
    def describe_number(db: Session, number: SipPhoneNumber) -> Dict[str, Any]:
        """to_dict() номера + имена привязанного ассистента и агента для интерфейса."""
        data = number.to_dict()
        assistant = SipGatewayService.load_assistant(db, number.assistant_type, number.assistant_id)
        data["assistant_name"] = getattr(assistant, "name", None)
        data["assistant_active"] = bool(getattr(assistant, "is_active", False)) if assistant else None
        agent = db.get(AgentConfig, number.agent_config_id) if number.agent_config_id else None
        data["agent_name"] = agent.name if agent else None
        return data

    @staticmethod
    def bind_number_to_agent(number: SipPhoneNumber, agent: AgentConfig) -> None:
        """Привязать номер к агенту обзвона: входящие идут через его голосового ассистента.

        Тип ассистента агента должен поддерживаться телефонией, иначе ValueError.
        """
        if agent.assistant_type not in SIP_SUPPORTED_ASSISTANT_TYPES:
            raise ValueError(f"Тип ассистента агента «{agent.assistant_type}» не поддерживается телефонией")
        voice_id = agent.get_voice_assistant_id()
        if not voice_id:
            raise ValueError("У агента нет голосового ассистента")
        number.agent_config_id = agent.id
        number.assistant_type = agent.assistant_type
        number.assistant_id = voice_id

    @staticmethod
    def sync_agent_numbers(db: Session, agent_id: uuid.UUID, assistant_type: Optional[str], assistant_id: Any) -> int:
        """Перевести номера агента на его нового голосового ассистента (после смены типа).

        Если новый тип телефонией не поддерживается, номера отвязываются целиком,
        чтобы входящий не ушёл на несуществующий хендлер.
        """
        numbers = db.query(SipPhoneNumber).filter(SipPhoneNumber.agent_config_id == agent_id).all()
        for number in numbers:
            if assistant_type in SIP_SUPPORTED_ASSISTANT_TYPES and assistant_id:
                number.assistant_type = assistant_type
                number.assistant_id = _parse_uuid(assistant_id)
            else:
                number.agent_config_id = None
                number.assistant_type = None
                number.assistant_id = None
        return len(numbers)

    @staticmethod
    def unbind_agent_numbers(db: Session, agent_id: uuid.UUID) -> int:
        """Отвязать номера агента перед его удалением (assistant_id без FK сам не обнулится)."""
        return SipGatewayService.sync_agent_numbers(db, agent_id, None, None)

    @staticmethod
    def load_assistant(db: Session, assistant_type: Optional[str], assistant_id: Any):
        """Вернуть объект ассистента нужного типа (или None). Только поддерживаемые телефонией типы."""
        aid = _parse_uuid(assistant_id)
        if not aid or assistant_type not in SIP_SUPPORTED_ASSISTANT_TYPES:
            return None
        if assistant_type == "openai":
            return db.query(AssistantConfig).filter(AssistantConfig.id == aid).first()
        if assistant_type == "gemini":
            return db.query(GeminiAssistantConfig).filter(GeminiAssistantConfig.id == aid).first()
        if assistant_type == "fish":
            return db.query(FishAssistantConfig).filter(FishAssistantConfig.id == aid).first()
        if assistant_type == "eleven":
            return db.query(ElevenAssistantConfig).filter(ElevenAssistantConfig.id == aid).first()
        return None

    # ------------------------------------------------------------------ calls
    @staticmethod
    def is_platform_number(db: Session, number: str) -> bool:
        """Номер — один из наших SIP-номеров (любого владельца)."""
        digits = normalize_sip_number(number or "")
        if not digits:
            return False
        try:
            for (raw,) in db.query(SipPhoneNumber.phone_number).all():
                if normalize_sip_number(raw or "") == digits:
                    return True
        except Exception as exc:
            logger.warning(f"[SIP] platform number check failed: {exc}")
        return False

    @staticmethod
    def queue_outbound_call(
        db: Session,
        *,
        user_id: uuid.UUID,
        to_number: str,
        caller_number: SipPhoneNumber,
        assistant_type: str,
        assistant_id: Any,
        metadata: Optional[Dict[str, Any]] = None,
        task_id: Optional[uuid.UUID] = None,
        gateway_id: Optional[str] = None,
    ) -> SipCall:
        """Поставить исходящий звонок в очередь. Отправит его на шлюз воркер с управляющим сокетом.

        Транк оператора пропускает только номера O!, поэтому остальные отклоняются сразу
        (ValueError), а не падают на транке: так же для ручного звонка, CRM и агента.
        """
        to_digits = normalize_sip_number(to_number)
        if not is_o_number(to_digits):
            raise ValueError(
                "Исходящие возможны только на номера O! (префиксы " + ", ".join(O_MOBILE_PREFIXES) + ")"
            )
        # Свой номер платформы — никогда не набираем (05.11.2026 агент принял номер,
        # который владелец отправил клиенту в Instagram, за номер клиента, позвонил
        # сам себе и час говорил сам с собой). Касается ВСЕХ наших номеров, не только
        # номера, с которого звоним.
        if SipGatewayService.is_platform_number(db, to_digits):
            logger.warning(f"[SIP] отклонён исходящий на собственный номер платформы {to_digits} (user {user_id})")
            raise ValueError(
                "Это номер самой платформы (номер агента), а не номер клиента — звонить на него нельзя."
            )
        # Жёсткий анти-долбёж: не ставим второй исходящий на тот же номер, если по
        # нему уже был звонок за последние OUTBOUND_MIN_GAP_PER_NUMBER. Срабатывает
        # на ЛЮБОМ пути постановки и не зависит от last_called_at. Защищает от
        # блокировки номера оператором (клиент сбросил → агент не долбит подряд).
        recent_call = (
            db.query(SipCall.id)
            .filter(
                SipCall.user_id == user_id,
                SipCall.direction == "outbound",
                SipCall.to_number == to_digits,
                SipCall.created_at >= _utcnow() - OUTBOUND_MIN_GAP_PER_NUMBER,
            )
            .first()
        )
        if recent_call is not None:
            logger.warning(
                f"[SIP] anti-flood: отклонён повторный исходящий на {to_digits} "
                f"(user {user_id}) — был звонок менее {int(OUTBOUND_MIN_GAP_PER_NUMBER.total_seconds() // 60)} мин назад"
            )
            raise ValueError(
                "Этому номеру уже звонили только что — повторный звонок будет позже, "
                "чтобы не беспокоить клиента подряд."
            )
        if assistant_type == "eleven":
            # Минуты Eleven-карточек (и агентов) платятся из кошелька: пустой — не набираем номер
            from backend.services.wallet_service import CALL_MIN_SECONDS, WalletService
            if not WalletService.can_start_call(db, user_id, CALL_MIN_SECONDS, outbound=True):
                raise ValueError("Баланс кошелька исчерпан — пополните кошелёк, чтобы звонить")
        call = SipCall(
            id=uuid.uuid4(),
            gateway_id=gateway_id or caller_number.gateway_id or settings.SIP_GATEWAY_DEFAULT_ID,
            direction="outbound",
            status=SipCallStatus.QUEUED,
            user_id=user_id,
            phone_number_id=caller_number.id,
            task_id=task_id,
            assistant_type=assistant_type,
            assistant_id=_parse_uuid(assistant_id),
            did=caller_number.phone_number,
            to_number=to_digits,
            call_metadata=metadata or {},
        )
        db.add(call)
        db.commit()
        db.refresh(call)
        logger.info(f"[SIP] queued outbound call {call.id}: {call.did} -> {call.to_number} via {call.gateway_id}")
        return call

    @staticmethod
    def claim_queued_calls(db: Session, gateway_id: str, limit: int) -> List[SipCall]:
        """
        Атомарно забрать до `limit` исходящих из очереди шлюза и перевести их в 'dialing'.
        FOR UPDATE SKIP LOCKED — несколько воркеров Gunicorn не возьмут один звонок дважды.
        """
        if limit <= 0:
            return []
        try:
            rows = (
                db.query(SipCall)
                .filter(
                    SipCall.gateway_id == gateway_id,
                    SipCall.status == SipCallStatus.QUEUED,
                    SipCall.created_at <= _utcnow(),  # отложенные повторы ждут своего времени
                )
                .order_by(SipCall.created_at.asc())
                .with_for_update(skip_locked=True)
                .limit(limit)
                .all()
            )
            now = _utcnow()
            for call in rows:
                call.status = SipCallStatus.DIALING
                call.dialed_at = now
                call.attempts = (call.attempts or 0) + 1
            db.commit()
            return rows
        except Exception as exc:
            db.rollback()
            logger.error(f"[SIP] claim_queued_calls failed: {exc}")
            return []

    @staticmethod
    def active_outbound_count(db: Session, gateway_id: str) -> int:
        return (
            db.query(SipCall)
            .filter(
                SipCall.gateway_id == gateway_id,
                SipCall.direction == "outbound",
                SipCall.status.in_([SipCallStatus.DIALING, SipCallStatus.RINGING, SipCallStatus.ANSWERED]),
            )
            .count()
        )

    @staticmethod
    def originate_payload(call: SipCall) -> Dict[str, Any]:
        return {
            "type": "originate",
            "call_id": str(call.id),
            "to": call.to_number,
            "caller_id": call.did,
            "assistant_id": str(call.assistant_id) if call.assistant_id else "",
            "assistant_type": call.assistant_type or "",
            "metadata": call.call_metadata or {},
        }

    @staticmethod
    def get_or_create_inbound_call(
        db: Session,
        *,
        call_id: uuid.UUID,
        gateway_id: str,
        did: str,
        caller: str,
        number: Optional[SipPhoneNumber],
    ) -> SipCall:
        """Строка входящего звонка. Может быть создана и событием 'started', и медиа-сокетом — кто первый."""
        call = db.get(SipCall, call_id)
        if call:
            return call
        call = SipCall(
            id=call_id,
            gateway_id=gateway_id,
            direction="inbound",
            status=SipCallStatus.ANSWERED,
            user_id=number.user_id if number else None,
            phone_number_id=number.id if number else None,
            assistant_type=number.assistant_type if number else None,
            assistant_id=number.assistant_id if number else None,
            did=normalize_sip_number(did) or did,
            caller=normalize_sip_number(caller) or caller,
            call_metadata={},
        )
        db.add(call)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            call = db.get(SipCall, call_id)
        return call

    # ------------------------------------------------------------------ events from the bridge
    @staticmethod
    def apply_bridge_event(db: Session, event: Dict[str, Any]) -> Optional[SipCall]:
        """Применить событие call.event от моста к sip_calls / tasks / agent_calls."""
        call_id = _parse_uuid(event.get("call_id"))
        if not call_id:
            return None
        kind = event.get("event")
        gateway_id = event.get("gateway_id") or settings.SIP_GATEWAY_DEFAULT_ID
        call = db.get(SipCall, call_id)

        if call is None:
            if event.get("direction") == "inbound":
                number = SipGatewayService.find_number(db, event.get("did", ""))
                call = SipGatewayService.get_or_create_inbound_call(
                    db, call_id=call_id, gateway_id=gateway_id,
                    did=event.get("did", ""), caller=event.get("caller", ""), number=number,
                )
            else:
                logger.warning(f"[SIP] event {kind} for unknown outbound call {call_id}")
                return None

        now = _utcnow()
        if event.get("trunk_host"):
            call.trunk_host = event["trunk_host"]

        if kind == "started":
            if call.direction == "outbound" and call.status == SipCallStatus.QUEUED:
                call.status = SipCallStatus.DIALING
                call.dialed_at = call.dialed_at or now
        elif kind == "answered":
            call.status = SipCallStatus.ANSWERED
            call.answered_at = call.answered_at or now
        elif kind == "ended":
            call.status = SipCallStatus.COMPLETED
            call.ended_at = now
            call.end_reason = event.get("reason") or "ended"
            if event.get("duration_sec") is not None:
                call.duration_sec = float(event["duration_sec"])
            elif call.answered_at:
                call.duration_sec = round((now - call.answered_at).total_seconds(), 1)
            SipGatewayService._finish_task(db, call, success=True)
        elif kind == "failed":
            reason = event.get("reason") or "failed"
            dial = {k: event[k] for k in ("dial_cause", "ringing", "dial_seconds") if event.get(k) is not None}
            if dial:
                call.call_metadata = {**(call.call_metadata or {}), "dial": dial}
            if (
                call.direction == "outbound"
                and "dial_seconds" not in event
                and reason in ("trunk_unavailable", "congestion")
                and call.dialed_at is not None
                and now - call.dialed_at >= OLD_BRIDGE_REJECT_AFTER
            ):
                logger.info(f"[SIP] call {call.id}: '{reason}' after {(now - call.dialed_at).total_seconds():.0f}s "
                            f"of dialing — the client declined, not retrying")
                reason = "rejected"
            if (
                call.direction == "outbound"
                and reason in RETRYABLE_FAIL_REASONS
                and (call.attempts or 0) < MAX_ORIGINATE_ATTEMPTS
            ):
                # Вернуть в очередь, следующая попытка не раньше чем через RETRY_DELAY_SECONDS
                call.status = SipCallStatus.QUEUED
                call.end_reason = reason
                call.created_at = now + timedelta(seconds=RETRY_DELAY_SECONDS)
                logger.info(f"[SIP] call {call.id} requeued after '{reason}' (attempt {call.attempts})")
            else:
                call.status = SipCallStatus.FAILED
                call.ended_at = now
                call.end_reason = reason
                SipGatewayService._finish_task(db, call, success=False)
                db.commit()
                try:
                    from backend.services.agent_call_finalizer import AgentCallFinalizer
                    AgentCallFinalizer.on_call_failed(db, call)
                except Exception as exc:
                    logger.warning(f"[SIP] agent finalization for failed call {call.id} failed: {exc}")
        db.commit()
        return call

    @staticmethod
    def _finish_task(db: Session, call: SipCall, success: bool) -> None:
        """Обновить Task и AgentCall, если звонок был запущен планировщиком/CRM."""
        if not call.task_id:
            return
        task = db.get(Task, call.task_id)
        if task:
            if success:
                task.status = TaskStatus.COMPLETED
                task.call_completed_at = _utcnow()
                task.call_result = f"Call completed via SIP gateway. Duration: {call.duration_sec or 0}s. Session: {call.id}"
            else:
                task.status = TaskStatus.FAILED
                task.call_result = f"Call failed via SIP gateway: {call.end_reason}"
        agent_call = db.query(AgentCall).filter(AgentCall.source_task_id == call.task_id).first()
        if agent_call:
            agent_call.call_session_id = str(call.id)
            if success:
                # Статус оставляем 'calling': PostCall-финализация забирает звонок только из него.
                agent_call.duration_seconds = int(call.duration_sec or 0)
                agent_call.completed_at = _utcnow()
            else:
                agent_call.status = "no_answer" if call.end_reason in CALLEE_FAIL_REASONS else "failed"
                agent_call.completed_at = _utcnow()

    # ------------------------------------------------------------------ post-call
    @staticmethod
    def tag_conversations(db: Session, call: SipCall, started_at: datetime) -> int:
        """
        Проставить номер и направление в conversations, записанных хендлером за время звонка.
        Хендлеры пишут caller_number=None; PostCall и CRM ищут транскрипт по номеру.
        """
        if not call.assistant_id:
            return 0
        if call.direction == "inbound":
            phone, direction = call.caller, "INBOUND"
        else:
            phone, direction = call.to_number, "OUTBOUND"
        if not phone:
            return 0
        model = {"gemini": GeminiConversation, "fish": FishConversation, "eleven": ElevenConversation}.get(
            call.assistant_type, Conversation)
        if call.conversation_session_id:
            # Хендлер писал диалог под session_id = id звонка (Fish/Eleven) — привязка точная.
            rows = db.query(model).filter(
                model.assistant_id == call.assistant_id,
                model.session_id == call.conversation_session_id,
            ).all()
        else:
            # Остальные хендлеры: по ассистенту и окну времени звонка.
            rows = (
                db.query(model)
                .filter(
                    model.assistant_id == call.assistant_id,
                    model.created_at >= started_at - timedelta(seconds=10),
                    model.created_at <= _utcnow() + timedelta(seconds=5),
                    or_(model.caller_number.is_(None), model.caller_number == "", model.caller_number == "unknown"),
                )
                .all()
            )
        from backend.services.conversation_service import ConversationService
        phone = ConversationService._normalize_phone(phone)
        if phone == "unknown":
            return 0
        # Контакт CRM: хендлеры сохраняют диалог без номера, поэтому создаём
        # (или обновляем) карточку здесь, когда номер звонка уже известен.
        contact_id = SipGatewayService._ensure_crm_contact(db, call, phone)
        for conv in rows:
            conv.caller_number = phone
            if hasattr(conv, "call_direction"):
                conv.call_direction = direction
            if contact_id and hasattr(conv, "contact_id") and not conv.contact_id:
                conv.contact_id = contact_id
        if rows or contact_id:
            db.commit()
        return len(rows)

    @staticmethod
    def _ensure_crm_contact(db: Session, call: SipCall, phone: str):
        """Найти/создать контакт CRM владельца ассистента по номеру звонка (без commit)."""
        from backend.services.conversation_service import ConversationService
        owner_id = call.user_id
        if not owner_id and call.assistant_id:
            assistant, _ = ConversationService._find_assistant_by_id(db, str(call.assistant_id))
            owner_id = getattr(assistant, "user_id", None)
        if not owner_id:
            return None
        try:
            with db.begin_nested():
                return ConversationService._get_or_create_contact(db, owner_id, phone)
        except Exception as exc:
            logger.warning(f"[SIP] call {call.id}: CRM contact upsert failed: {exc}")
            return None

    @staticmethod
    def link_conversation_session(db: Session, call: SipCall) -> None:
        """
        Найти session_id диалога, записанного хендлером за время звонка, и сохранить его в
        call.conversation_session_id (без commit). Fish/Eleven проставляют его при старте
        звонка; OpenAI/Gemini — нет, их диалог ищем по ассистенту, номеру и окну звонка
        (tag_conversations к этому моменту уже проставил номер).
        """
        if call.conversation_session_id or not call.assistant_id:
            return
        phone = call.caller if call.direction == "inbound" else call.to_number
        if not phone:
            return
        from backend.services.conversation_service import ConversationService
        phone = ConversationService._normalize_phone(phone)
        model = {"gemini": GeminiConversation, "fish": FishConversation, "eleven": ElevenConversation}.get(
            call.assistant_type, Conversation)
        start = call.answered_at or call.created_at
        end = call.ended_at or _utcnow()
        try:
            row = (
                db.query(model.session_id)
                .filter(
                    model.assistant_id == call.assistant_id,
                    model.caller_number == phone,
                    model.created_at >= start - timedelta(seconds=10),
                    model.created_at <= end + timedelta(seconds=60),
                )
                .order_by(model.created_at.asc())
                .first()
            )
        except Exception as exc:
            logger.warning(f"[SIP] call {call.id}: conversation lookup failed: {exc}")
            db.rollback()
            return
        if row and row.session_id:
            call.conversation_session_id = row.session_id

    @staticmethod
    def recording_urls_for_sessions(db: Session, session_ids) -> Dict[str, str]:
        """{session_id диалога: ссылка на запись звонка} для пачки диалогов одним запросом."""
        ids = [str(s) for s in session_ids if s]
        if not ids:
            return {}
        try:
            rows = (
                db.query(SipCall.conversation_session_id, SipCall.recording_url)
                .filter(SipCall.conversation_session_id.in_(ids), SipCall.recording_url.isnot(None))
                .all()
            )
        except Exception as exc:
            logger.warning(f"[SIP] recording lookup failed: {exc}")
            db.rollback()
            return {}
        return {r.conversation_session_id: r.recording_url for r in rows}

    @staticmethod
    def call_context_text(call: SipCall) -> str:
        """Текст контекста звонка, который дописывается к системному промпту."""
        meta = call.call_metadata or {}
        parts = []
        if call.direction == "outbound":
            parts.append("Это исходящий телефонный звонок, который ты инициируешь.")
            if meta.get("contact_name"):
                parts.append(f"Имя собеседника: {meta['contact_name']}.")
            if meta.get("task_title"):
                parts.append(f"Цель звонка: {meta['task_title']}.")
            if meta.get("task_description"):
                parts.append(f"Подробности: {meta['task_description']}")
            if meta.get("call_strategy"):
                parts.append(f"Стратегия разговора: {meta['call_strategy']}")
        else:
            # Звонок a128fccf (22.11.2026): на входящем агент сказал «я звоню показать…» — фраза исходящего сценария.
            parts.append("Это входящий телефонный звонок: позвонил клиент, а не ты — не говори «я вам звоню», "
                         "ты уже представился в приветствии, не представляйся снова.")
            if call.caller:
                parts.append(f"Номер звонящего: +{call.caller}.")
        now = bishkek_now()
        part = day_part(now.hour)
        parts.append(f"Сейчас в Бишкеке {_WEEKDAYS_RU[now.weekday()]}, {now:%H:%M} ({_DAYPART_WORD[part]}): "
                     f"прощаясь, желай по времени («хорошего дня» / «хорошего вечера»).")
        parts.append("Говори коротко, как по телефону. Функцию hangup_call вызывай только после того, как клиент "
                     "сам попрощался или ясно закончил разговор, — не пока он ещё говорит или уточняет время "
                     "и способ связи.")
        return " ".join(parts)

    @staticmethod
    def messenger_followup_hint(agent, db: Session) -> str:
        """Подсказка голосовому агенту: какие материалы он может пообещать прислать после звонка.

        Живой звонок 21.10.2026 (сессия 46bb1565): клиент попросил «скинь каталог / КП в WhatsApp
        после звонка», агент ответил «не смогу отправить файл в WhatsApp» — хотя у агента
        подключён WhatsApp и разбор звонка (PostCall) умеет отправлять файлы. Голосовой модели
        никто не сказал, что так можно. Обещание выполняет PostCall (правило materials_rule).
        """
        if agent is None:
            return ""
        channels = []
        try:
            from backend.models.agent_whatsapp import AgentWhatsAppAccount
            wa = db.query(AgentWhatsAppAccount).filter(AgentWhatsAppAccount.agent_config_id == agent.id).first()
            if wa is not None and wa.is_connected():
                channels.append("WhatsApp")
        except Exception as e:
            logger.warning(f"[SIP] messenger_followup_hint: WhatsApp check failed: {e}")
        try:
            from backend.models.agent_telegram_account import AgentTelegramAccount
            tg = db.query(AgentTelegramAccount).filter(AgentTelegramAccount.agent_config_id == agent.id).first()
            if tg is not None and tg.is_connected():
                channels.append("Telegram")
        except Exception as e:
            logger.warning(f"[SIP] messenger_followup_hint: Telegram check failed: {e}")
        if not channels:
            return ""
        where = " или ".join(channels)
        return (
            f"[Материалы после звонка] Ты можешь прислать клиенту материалы — КП, каталог, прайс, "
            f"файлы, адрес, ссылки — в {where}: их отправит система сразу после звонка. Если клиент "
            f"просит прислать — соглашайся одной фразой («да, сразу после звонка пришлю в {channels[0]}») "
            f"и уточни номер, только если он хочет на другой. Не говори, что не можешь отправить, и не "
            f"предлагай почту вместо мессенджера."
        )

    @staticmethod
    def inbound_recent_contacts_hint(call: SipCall, agent, db: Session) -> str:
        """Подсказка голосовому агенту для входящего с незнакомого номера.

        Ветка 2110-client-memory. Клиент мог писать нам с другого номера (WhatsApp
        на одном, звонит с другого) или звонить раньше — тогда он назовёт имя,
        компанию или скажет «я вам писал». Голосовой агент в этот момент вызывает
        find_client (поиск по всей базе агента: имя, компания, ниша, прежний
        номер, переписки) и продолжает с места.

        Список недавних клиентов (окно INBOUND_RECENT_CONTACTS_HOURS, было 1 ч)
        — только ориентир: чтобы модель понимала, кого ждать, а не повод
        угадывать. Блок компактный: голосовой слой GPT-Live видит лишь начало
        промпта. Пустая строка, если звонок не входящий или номер уже знаком.
        """
        if call.direction != "inbound" or agent is None or not call.caller:
            return ""
        from backend.services.agent_contact_phones import find_contact_by_phone
        try:
            if find_contact_by_phone(db, agent.id, call.caller) is not None:
                return ""
            since = datetime.utcnow() - timedelta(hours=max(1, settings.INBOUND_RECENT_CONTACTS_HOURS))
            recent = (
                db.query(AgentContact)
                .filter(
                    AgentContact.agent_config_id == agent.id,
                    AgentContact.updated_at >= since,
                )
                .order_by(AgentContact.updated_at.desc())
                .limit(5)
                .all()
            )
        except Exception as e:
            logger.warning(f"[SIP] inbound_recent_contacts_hint failed: {e}")
            return ""
        lines = [
            "Звонят с незнакомого номера. Это может быть новый клиент или прежний, который "
            "звонит с другого номера. Поздоровайся, спроси имя (один раз, не допрашивай). Как "
            "только клиент назвал имя или компанию, или сказал «я вам писал / мы переписывались / "
            "звонил с другого номера», СРАЗУ вызови find_client (имя, компания, ниша, прежний "
            "номер) и продолжай с места по его истории. При сомнении уточни одним вопросом, не "
            "угадывай; не нашёлся — говори как с новым клиентом."
        ]
        names = []
        for c in recent:
            label = (c.name or "").strip()
            if not label:
                continue
            extra = (c.company or "").strip()
            if not extra and isinstance(c.memory, dict):
                extra = str(c.memory.get("niche") or c.memory.get("industry") or "").strip()
            names.append(label + (f" ({extra})" if extra else ""))
        if names:
            lines.append("Недавно с нами общались: " + "; ".join(names) + ".")
        return "\n".join(lines)

    @staticmethod
    def inbound_known_contact_block(call: SipCall, agent, db: Session) -> str:
        """Узнавание клиента на входящем звонке с ИЗВЕСТНОГО номера (этап 3).

        До этой правки входящий звонок от уже знакомого контакта шёл «вхолодную»:
        в контекст попадал только номер звонящего, без имени, без памяти и без
        истории переписки. Клиент, который только что консультировался в
        WhatsApp/Telegram, звонил — и агент начинал с нуля («кто вы, чем
        занимаетесь»). Теперь по номеру поднимаем карточку контакта и единую
        межканальную хронологию (`build_conversation_timeline` — те же звонки +
        WhatsApp/Telegram/Instagram/SMS, что видит оркестратор) и отдаём их
        голосовой модели: «я вас помню, вы писали про …».

        Ключ связки — номер телефона (последние 9 цифр), основной или второй
        номер карточки. Возвращает пустую
        строку, если звонок не входящий, нет agent/caller, или номер не совпал
        ни с одним контактом (тогда отрабатывает inbound_recent_contacts_hint).
        Best-effort — любой сбой не должен рвать звонок (ловится выше).
        """
        if agent is None:
            return ""
        # По любому номеру клиента — основному или второму (ветка 2110-client-memory).
        from backend.services.agent_contact_phones import find_contact_by_phone
        contact = None
        outbound = call.direction == "outbound"
        if outbound:
            # Исходящий (аудит 12.11.2026): раньше память о клиенте приходила только через PreCall — модель
            # оркестратора. Упал PreCall (сеть, кредиты) — агент звонил вчерашнему клиенту «вхолодную».
            # Теперь карточка и хронология — из кода, как на входящем: клиент задачи, иначе номер.
            if call.task_id:
                from backend.models.task import Task
                task = db.get(Task, call.task_id)
                if task is not None and task.agent_contact_id:
                    from backend.models.agent_contact import AgentContact
                    contact = db.get(AgentContact, task.agent_contact_id)
            if contact is None and call.to_number:
                contact = find_contact_by_phone(db, agent.id, call.to_number)
        elif call.caller:
            contact = find_contact_by_phone(db, agent.id, call.caller)
        if contact is None:
            return ""

        name = (contact.name or "").strip()
        company = (contact.company or "").strip()
        memory = contact.memory if isinstance(contact.memory, dict) else {}

        def _mem(*keys: str) -> str:
            for k in keys:
                v = memory.get(k)
                if isinstance(v, str) and v.strip():
                    return v.strip()
            return ""

        niche = _mem("niche", "industry")
        need = _mem("direction_need", "needs")
        summary = _mem("summary")
        best_time = _mem("best_time")

        # Звонок 27.10.2026 (сессия f50d0b4e): здесь было «ты уже общался с ним раньше» — на «помните
        # меня?» агент ответил «помню, рада снова слышать», а через фразу бэкенд по хронологии сказал
        # «мы не успели поговорить — был только пропущенный звонок». Номер в CRM ≠ состоявшийся разговор.
        head = ("Ты звонишь клиенту, который уже есть в CRM." if outbound
                else "Звонит клиент, который уже есть в CRM.")
        if name:
            head += f" Имя: {name}" + (f" ({company})" if company else "") + "."
        elif company:
            head += f" Компания: {company}."
        lines = [head]
        if niche:
            lines.append(f"Ниша: {niche}.")
        if need:
            lines.append(f"Запрос клиента: {need}.")
        if summary:
            lines.append(f"Что знаем о клиенте: {summary}")
        if best_time:
            lines.append(f"Удобное время: {best_time}.")
        lines.append(
            "Если знаешь имя — обращайся по имени и продолжай с места: НЕ "
            "спрашивай заново то, что уже известно. Что было на самом деле — "
            "только в хронологии ниже. Если там нет состоявшегося разговора (только "
            "пропущенный звонок или сообщения), не говори «помню наш разговор» и не "
            "выдумывай его — скажи как есть («да, вижу, мы вам звонили» / «вы нам писали про …»)."
        )

        # Единая межканальная история — компактно (голосовой слой видит только
        # начало промпта, длинная лента вытеснила бы знания о компании).
        timeline = ""
        try:
            from backend.services.agent_orchestrator import build_conversation_timeline
            timeline = build_conversation_timeline(db, contact, max_events=10)
        except Exception as e:
            logger.warning(f"[SIP] inbound_known_contact_block timeline failed: {e}")

        bookings = SipGatewayService.contact_bookings_line(db, contact)
        if bookings:
            lines.append(bookings)
        try:
            from backend.services.order_service import contact_orders_line
            orders = contact_orders_line(db, contact)
        except Exception as e:
            logger.warning(f"[SIP] contact orders failed: {e}")
            orders = ""
        if orders:
            lines.append(orders)
        return "\n".join(lines) + (timeline or "")

    @staticmethod
    def contact_bookings_line(db: Session, contact) -> str:
        """Ближайшие записи клиента одной строкой (шаг 2.6 Voksy Beauty): агент сразу видит, о какой записи
        речь, а подтверждает, переносит и отменяет функциями client_bookings / change_booking. Только данные."""
        try:
            from backend.models.booking import Booking
            from backend.services import booking_service as bs
            from sqlalchemy import or_
            from backend.services.client_cabinet import _phones_of_contact, client_label
            # Звонок 65a745fc: запись первого звонка лежала без карточки (по номеру) — строка была пуста, и агент
            # предложил «записаться», хотя клиентка уже записана. Как «Мои записи»: карточка + записи без
            # карточки с её номером (или в карточке другого агента того же владельца — номер тот же человек).
            phones = _phones_of_contact(contact)
            mine = or_(Booking.contact_id == contact.id, Booking.client_phone.in_(phones)) if phones \
                else Booking.contact_id == contact.id
            rows = (db.query(Booking).filter(Booking.user_id == contact.user_id, mine,
                                             Booking.status.in_(("booked", "confirmed")),
                                             Booking.start_at > bs.now_utc())
                    .order_by(Booking.start_at).limit(6).all())
        except Exception as e:
            logger.warning(f"[SIP] contact bookings failed: {e}")
            db.rollback()
            return ""
        if not rows:
            return ""
        items, seen = [], set()
        for b in rows:
            key = str(b.visit_id or b.id)
            if key in seen:
                continue
            seen.add(key)
            parts = [x for x in rows if x.visit_id == b.visit_id] if b.visit_id else [b]
            items.append(client_label(parts) + (" (подтверждена)" if b.status == "confirmed" else " (не подтверждена)"))
            if len(items) >= 3:
                break
        return "Записи клиента впереди: " + "; ".join(items) + "."

    @staticmethod
    def resolve_greeting(call: SipCall, number: Optional[SipPhoneNumber], assistant,
                         db: Optional[Session] = None) -> Optional[str]:
        """
        Первая фраза звонка. Исходящий: custom_greeting задачи (PreCall агента) →
        first_phrase номера → приветствие ассистента. Входящий на номер агента:
        first_phrase номера → inbound_first_phrase агента → приветствие ассистента;
        {name} — имя из метаданных звонка или из контакта агента с этим номером.
        """
        meta = call.call_metadata or {}
        contact_name = meta.get("contact_name") or ""
        greeting = None
        if call.direction == "outbound":
            greeting = meta.get("custom_greeting") or None
        if not greeting and number is not None and number.first_phrase:
            greeting = number.first_phrase
        agent = None
        if call.direction == "inbound" and db is not None and number is not None and number.agent_config_id:
            agent = db.get(AgentConfig, number.agent_config_id)
            if not greeting and agent is not None and agent.inbound_first_phrase:
                greeting = agent.inbound_first_phrase
        if not greeting:
            greeting = getattr(assistant, "greeting_message", None)
        personalize = bool(getattr(settings, "SIP_GREETING_PERSONALIZE", True))
        if greeting and ("{name}" in greeting or personalize):
            if not contact_name and agent is not None and call.caller:
                try:
                    from backend.services.agent_contact_phones import find_contact_by_phone
                    contact = find_contact_by_phone(db, agent.id, call.caller)
                    contact_name = (contact.name or "") if contact else ""
                except Exception as e:  # приветствие важнее имени
                    logger.warning(f"[SIP] greeting: contact lookup failed: {e}")
        if greeting and "{name}" in greeting:
            if contact_name:
                greeting = greeting.replace("{name}", contact_name)
            else:
                # «Салам, {name}!» без имени → «Салам!», а не «Салам, !»
                greeting = re.sub(r",?\s*\{name\}", "", greeting)
            greeting = " ".join(greeting.split())
        if greeting and personalize:
            greeting = personalize_greeting(greeting, spoken_name(first_name(contact_name)))
        return greeting
