"""
Собственная SIP-телефония: эндпоинты для моста шлюза и API номеров/звонков.

WebSocket (для моста, авторизация по токену SIP_GATEWAY_TOKEN):
  * /ws/sip-gateway/control  — одно постоянное соединение на шлюз. Мост шлёт
    hello и события звонков; бэкенд шлёт команды originate/hangup. Очередь
    исходящих живёт в таблице sip_calls, воркер с этим сокетом её разгребает.
  * /ws/sip/{call_id}        — медиа одного звонка. Первым сообщением "start",
    дальше бинарный PCM16 8 кГц. Звонок заворачивается в браузерный хендлер
    OpenAI (GPT-Live) / Gemini / Fish через backend.websockets.sip_media_adapter.

HTTP (JWT пользователя):
  * /api/sip/numbers         — номера от оператора и привязка к ассистентам
  * /api/sip/calls           — журнал и ручной запуск исходящего
  * /api/sip/gateways        — состояние подключённых шлюзов (этого воркера)

Протокол моста описан в infra/sip-gateway/README.md.
ВАЖНО: роутер должен подключаться в app.py ДО websocket.router, иначе
/ws/{assistant_id} перехватит /ws/sip/... и /ws/sip-gateway/control.
"""

import asyncio
import json
import os
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import set_committed_value

from backend.core.config import settings
from backend.core.dependencies import get_current_user
from backend.core.logging import get_logger
from backend.db.session import SessionLocal, get_db
from backend.db.session import release_connection
from backend.models.user import User
from backend.models.sip_gateway import (
    SipPhoneNumber,
    SipCall,
    SipCallStatus,
    SIP_SUPPORTED_ASSISTANT_TYPES,
    O_MOBILE_PREFIXES,
    is_o_number,
    normalize_sip_number,
)
from backend.models.agent_config import AgentConfig
from backend.models.task import Task, TaskStatus
from backend.services.sip_gateway_service import SipGatewayService
from backend.services.call_transcript import CallTranscript
from backend.services.agent_call_finalizer import AgentCallFinalizer
from backend.services import agent_voice_context
from backend.websockets.live_client import G711_AVAILABLE, LIVE_VOICE_INSTRUCTIONS_MAX_CHARS
from backend.websockets.sip_media_adapter import HandlerSocket
from backend.websockets.handler_live import handle_live_websocket_connection
from backend.websockets.handler_gemini import handle_gemini_websocket_connection
from backend.websockets.handler_fish import handle_fish_websocket_connection, DEFAULT_GREETING as FISH_DEFAULT_GREETING
from backend.websockets.handler_eleven import handle_eleven_websocket_connection
from backend.websockets.call_log import CallLogRecorder

# Браузерный хендлер для каждого типа ассистента, поддерживаемого телефонией.
# Новый провайдер подключается сюда + в SIP_SUPPORTED_ASSISTANT_TYPES + HANDLER_IN_RATE адаптера.
SIP_HANDLERS = {
    "openai": handle_live_websocket_connection,  # GPT-Live (gpt-live-1), full-duplex
    "gemini": handle_gemini_websocket_connection,
    "fish": handle_fish_websocket_connection,
    "eleven": handle_eleven_websocket_connection,  # каскад с ElevenLabs TTS или GPT-Live (voice_engine карточки)
}

logger = get_logger(__name__)
router = APIRouter()

# Шлюзы, подключённые к ЭТОМУ воркеру: gateway_id -> состояние
GATEWAYS: Dict[str, Dict[str, Any]] = {}

POLL_INTERVAL = 1.0
STALE_DIALING_SECONDS = 180
STALE_ANSWERED_SECONDS = 2 * 3600


_tables_ready = False


def _ensure_tables() -> None:
    """
    Создать sip_phone_numbers / sip_calls, если их нет. Идемпотентно и дёшево.
    Страховка: воркер, который делает create_all на старте, на Render иногда
    убивается по таймауту, и остальные стартуют без миграций.
    """
    global _tables_ready
    if _tables_ready:
        return
    try:
        from sqlalchemy import text
        from backend.models.base import Base
        from backend.db.session import engine  # общий пул (у models.base — отдельный движок)
        Base.metadata.create_all(engine, tables=[SipPhoneNumber.__table__, SipCall.__table__], checkfirst=True)
    except Exception as exc:
        logger.error(f"[SIP] ensure tables failed: {exc}")
        return
    try:
        # Колонки, добавленные после создания таблиц (create_all их не дописывает).
        # ALTER берёт эксклюзивную блокировку даже с IF NOT EXISTS, а медиа-сокеты держат
        # транзакции по sip_calls весь звонок — поэтому ALTER только для отсутствующих колонок и с
        # lock_timeout: не дождались блокировки — повторим при следующем подключении (_tables_ready = False).
        missing_sql = {
            # дублирует alembic/versions/add_sip_number_agent_binding.py
            ("sip_phone_numbers", "agent_config_id"):
                "ALTER TABLE sip_phone_numbers ADD COLUMN IF NOT EXISTS agent_config_id UUID "
                "REFERENCES agent_configs(id) ON DELETE SET NULL",
            # стенограмма звонка (services/call_transcript.py); отдельной ревизии Alembic нет
            ("sip_calls", "transcript"): "ALTER TABLE sip_calls ADD COLUMN IF NOT EXISTS transcript JSON",
            # запись звонка (MixMonitor → мост → R2), см. upload_recording
            ("sip_calls", "recording_url"): "ALTER TABLE sip_calls ADD COLUMN IF NOT EXISTS recording_url VARCHAR(500)",
        }
        with engine.begin() as conn:
            existing = {
                (row[0], row[1]) for row in conn.execute(text(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_name IN ('sip_phone_numbers', 'sip_calls')"
                ))
            }
            todo = [sql for key, sql in missing_sql.items() if key not in existing]
            if todo:
                conn.execute(text("SET LOCAL lock_timeout = '3s'"))
                for sql in todo:
                    conn.execute(text(sql))
    except Exception as exc:
        logger.error(f"[SIP] ensure columns failed: {exc}")
        return
    _tables_ready = True


def _token_ok(token: Optional[str]) -> bool:
    expected = settings.SIP_GATEWAY_TOKEN
    if not expected:
        logger.error("[SIP] SIP_GATEWAY_TOKEN is not configured on the backend")
        return False
    return bool(token) and token == expected


def _wa_token_ok(token: Optional[str]) -> bool:
    """Токен шлюза звонков WhatsApp (infra/wa-call-gateway/): медиа-сокет и запись звонка — общие с SIP."""
    expected = settings.WA_CALL_GATEWAY_TOKEN
    return bool(expected) and bool(token) and token == expected


# =============================================================================
# Управляющий сокет шлюза
# =============================================================================


@router.websocket("/ws/sip-gateway/control")
async def sip_gateway_control(
    websocket: WebSocket,
    token: Optional[str] = Query(None),
    gateway: str = Query("sip-gw-1"),
):
    if not _token_ok(token):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await websocket.accept()
    _ensure_tables()
    gateway_id = gateway or settings.SIP_GATEWAY_DEFAULT_ID
    state: Dict[str, Any] = {
        "gateway_id": gateway_id,
        "connected_at": time.time(),
        "last_seen": time.time(),
        "max_outbound": 4,
        "public_ip": None,
        "version": None,
        "worker_pid": os.getpid(),
        "events": 0,
        "websocket": websocket,
    }
    GATEWAYS[gateway_id] = state
    logger.info(f"[SIP] gateway '{gateway_id}' control socket connected (worker {os.getpid()})")

    poll_task = asyncio.create_task(_originate_loop(websocket, state))
    try:
        while True:
            message = await websocket.receive_text()
            state["last_seen"] = time.time()
            try:
                data = json.loads(message)
            except json.JSONDecodeError:
                continue
            mtype = data.get("type")
            if mtype == "hello":
                state["max_outbound"] = int(data.get("max_outbound") or 4)
                state["public_ip"] = data.get("public_ip")
                state["version"] = data.get("version")
                logger.info(
                    f"[SIP] gateway '{gateway_id}' hello: version={state['version']} "
                    f"ip={state['public_ip']} max_outbound={state['max_outbound']} "
                    f"active_calls={len(data.get('active_calls') or [])}"
                )
            elif mtype == "call.event":
                state["events"] += 1
                data.setdefault("gateway_id", gateway_id)
                # Синхронная запись в БД — в потоке: в этом же воркере идут звонки,
                # а каждый запрос к удалённой БД держал event loop сотни мс.
                await asyncio.to_thread(_apply_bridge_event_sync, data)
            elif mtype in ("pong", "status"):
                pass
            else:
                logger.debug(f"[SIP] gateway '{gateway_id}' sent unknown message type {mtype}")
    except WebSocketDisconnect:
        logger.info(f"[SIP] gateway '{gateway_id}' control socket disconnected")
    except Exception as exc:
        logger.error(f"[SIP] gateway '{gateway_id}' control socket error: {exc}", exc_info=True)
    finally:
        poll_task.cancel()
        if GATEWAYS.get(gateway_id) is state:
            GATEWAYS.pop(gateway_id, None)


def _apply_bridge_event_sync(data: Dict[str, Any]) -> None:
    """Событие моста → БД (вызывается в потоке, см. control-сокет)."""
    db = SessionLocal()
    try:
        SipGatewayService.apply_bridge_event(db, data)
    except Exception as exc:
        db.rollback()
        logger.error(f"[SIP] failed to apply event {data.get('event')} for {data.get('call_id')}: {exc}", exc_info=True)
    finally:
        db.close()


def _claim_outbound_sync(gateway_id: str, max_outbound: int, sweep: bool) -> list:
    """
    Забрать исходящие из очереди (+ уборка зависших) — синхронно, в потоке.
    Возвращает [(payload, строка для лога)]. Раньше это шло прямо в event loop
    раз в секунду: 3 запроса к удалённой БД ≈ 0.5 с блокировки каждые ~1.5 с
    во всех звонках этого воркера (рваный звук в распознавание, задержки ответа).
    """
    db = SessionLocal()
    try:
        active = SipGatewayService.active_outbound_count(db, gateway_id)
        free = max_outbound - active
        calls = SipGatewayService.claim_queued_calls(db, gateway_id, free) if free > 0 else []
        out = [
            (SipGatewayService.originate_payload(call), f"{call.did} -> {call.to_number} (call {call.id})")
            for call in calls
        ]
        if sweep:
            _sweep_stale_calls(db, gateway_id)
        return out
    finally:
        db.close()


async def _originate_loop(websocket: WebSocket, state: Dict[str, Any]) -> None:
    """Раз в секунду забирает исходящие из очереди и отправляет на шлюз. Раз в 30 с — ping и уборка зависших."""
    gateway_id = state["gateway_id"]
    last_ping = time.time()
    last_sweep = time.time()
    while True:
        try:
            await asyncio.sleep(POLL_INTERVAL)
            sweep = time.time() - last_sweep > 30
            if sweep:
                last_sweep = time.time()
            claimed = await asyncio.to_thread(
                _claim_outbound_sync, gateway_id, int(state.get("max_outbound") or 4), sweep
            )
            for payload, label in claimed:
                await websocket.send_text(json.dumps(payload))
                logger.info(f"[SIP] originate sent to '{gateway_id}': {label}")
            if time.time() - last_ping > 30:
                last_ping = time.time()
                await websocket.send_text(json.dumps({"type": "ping"}))
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.warning(f"[SIP] originate loop for '{gateway_id}': {exc}")
            await asyncio.sleep(2)


def _sweep_stale_calls(db: Session, gateway_id: str) -> None:
    """Звонки, по которым шлюз так и не прислал результат (перезапуск моста и т.п.)."""
    now = datetime.utcnow()
    stale_dialing = (
        db.query(SipCall)
        .filter(
            SipCall.gateway_id == gateway_id,
            SipCall.status == SipCallStatus.DIALING,
            SipCall.dialed_at < now - timedelta(seconds=STALE_DIALING_SECONDS),
        )
        .all()
    )
    for call in stale_dialing:
        SipGatewayService.apply_bridge_event(db, {
            "call_id": str(call.id), "event": "failed", "reason": "gateway_timeout", "gateway_id": gateway_id,
        })
    stale_answered = (
        db.query(SipCall)
        .filter(
            SipCall.gateway_id == gateway_id,
            SipCall.status == SipCallStatus.ANSWERED,
            SipCall.answered_at < now - timedelta(seconds=STALE_ANSWERED_SECONDS),
        )
        .all()
    )
    for call in stale_answered:
        SipGatewayService.apply_bridge_event(db, {
            "call_id": str(call.id), "event": "ended", "reason": "stale", "gateway_id": gateway_id,
        })


# =============================================================================
# Медиа-сокет одного звонка
# =============================================================================


# Сторож звонка (ветка 0611-ig-voice-fix). 05.11.2026 агент позвонил на СВОЙ же
# номер и час говорил сам с собой: мост кладёт трубку только через 3600 с
# (MAX_CALL_SECONDS на VPS). Теперь бэкенд сам завершает звонок: жёсткий предел
# длительности и тишина — никто на линии ничего не сказал (по стенограмме) дольше
# SIP_IDLE_HANGUP_SECONDS. 0 = выключено.
SIP_MAX_CALL_SECONDS = int(os.getenv("SIP_MAX_CALL_SECONDS", "1500"))
SIP_IDLE_HANGUP_SECONDS = int(os.getenv("SIP_IDLE_HANGUP_SECONDS", "150"))
# Аудит 05.12.2026: сторож тишины считал речью и самого агента — на автоответчике / пустой линии агент
# говорит сам с собой, и звонок шёл до 150 с тишины, а то и до предела 25 мин (минута голоса + минута
# оператора, у бесплатных аккаунтов — за счёт платформы). Теперь отдельно по речи КЛИЕНТА:
#   • исходящий, а собеседник за SIP_OUTBOUND_FIRST_WORDS_SECONDS не сказал ни слова — кладём трубку;
#   • клиент молчит SIP_CALLER_IDLE_SECONDS подряд (говорит только агент) — кладём трубку.
# 0 = выключено.
SIP_OUTBOUND_FIRST_WORDS_SECONDS = int(os.getenv("SIP_OUTBOUND_FIRST_WORDS_SECONDS", "45"))
SIP_CALLER_IDLE_SECONDS = int(os.getenv("SIP_CALLER_IDLE_SECONDS", "90"))


async def _safe_wrap_up(fn, call_id: str) -> None:
    try:
        await fn()
    except Exception as exc:  # noqa: BLE001 — подсказка не удалась: трубку всё равно положит сторож
        logger.warning(f"[SIP-MEDIA] call {call_id}: wrap-up failed: {exc}")


def watchdog_reason(transcript: CallTranscript, started: float, now: float, outbound: bool = False):
    """Причина положить трубку по тишине / длительности: (код, текст для журнала) или None."""
    user_spoke = bool(getattr(transcript, "user_spoke", False))
    last_user_at = getattr(transcript, "last_user_at", None) or now
    if SIP_MAX_CALL_SECONDS and now - started > SIP_MAX_CALL_SECONDS:
        return "max_duration", f"Звонок длится дольше {SIP_MAX_CALL_SECONDS // 60} мин — бэкенд завершает его"
    if SIP_IDLE_HANGUP_SECONDS and now - transcript.last_activity_at > SIP_IDLE_HANGUP_SECONDS:
        return "idle_silence", f"На линии {SIP_IDLE_HANGUP_SECONDS} с никто не говорит — бэкенд завершает звонок"
    if (outbound and SIP_OUTBOUND_FIRST_WORDS_SECONDS and not user_spoke
            and now - started > SIP_OUTBOUND_FIRST_WORDS_SECONDS):
        return ("no_caller_speech",
                f"Исходящий: собеседник {SIP_OUTBOUND_FIRST_WORDS_SECONDS} с не сказал ни слова (автоответчик, "
                "пустая линия) — бэкенд завершает звонок")
    if (SIP_CALLER_IDLE_SECONDS and user_spoke
            and now - last_user_at > SIP_CALLER_IDLE_SECONDS):
        return ("caller_silent",
                f"Клиент молчит {SIP_CALLER_IDLE_SECONDS} с, говорит только агент — бэкенд завершает звонок")
    return None


async def _call_watchdog(socket: HandlerSocket, transcript: CallTranscript, call_id: str,
                         limit_sec: int = 0, outbound: bool = False) -> None:
    """limit_sec — длительность звонка из настроек агента (services/call_limits.py): за WRAP_UP_BEFORE_SEC агент
    закругляется сам, через HARD_GRACE_SEC после предела трубку кладёт код."""
    from backend.services import call_limits
    started = time.time()
    wrap_task = None
    while not socket.closed and not socket.ended_by_bridge:
        await asyncio.sleep(5)
        now = time.time()
        if limit_sec and wrap_task is None and now - started >= max(0, limit_sec - call_limits.WRAP_UP_BEFORE_SEC):
            call_log = CallLogRecorder.current()
            fn = getattr(socket, "wrap_up", None)
            if call_log is not None:
                call_log.add("session", f"Время звонка подходит к концу (предел {limit_sec // 60} мин в настройках "
                                        f"агента): агент подводит итог и прощается"
                             + ("" if fn else " — движок не принимает подсказку, трубку положит код"))
            logger.info(f"[SIP-MEDIA] call {call_id}: time limit {limit_sec}s — wrap-up")
            wrap_task = asyncio.create_task(_safe_wrap_up(fn, call_id)) if fn else True
            continue
        reason = None
        if limit_sec and now - started > limit_sec + call_limits.HARD_GRACE_SEC:
            reason = "time_limit"
            text = (f"Предел длительности звонка {limit_sec // 60} мин: агент не завершил разговор сам — "
                    f"бэкенд кладёт трубку")
        else:
            found = watchdog_reason(transcript, started, now, outbound)
            if found:
                reason, text = found
        if reason is None:
            continue
        logger.warning(f"[SIP-MEDIA] call {call_id}: watchdog {reason}")
        call_log = CallLogRecorder.current()
        if call_log is not None:
            call_log.add("sip", text, level="warning")
        if reason == "time_limit":
            await socket._hangup_after_drain(reason)   # сначала мост доигрывает прощание
        await socket.hangup(reason)
        # Хендлер выходит по закрытию входного потока (receive → WebSocketDisconnect).
        await socket._queue.put(None)
        return


@router.websocket("/ws/sip/{call_id}")
async def sip_media(
    websocket: WebSocket,
    call_id: str,
    token: Optional[str] = Query(None),
    gateway: str = Query("sip-gw-1"),
    db: Session = Depends(get_db),
):
    # Шлюз звонков WhatsApp ходит сюда же со своим токеном: звонок WhatsApp — третий вход в тех же
    # голосовых агентов (ТЗ docs/tz_whatsapp_calls.md), без своей логики разговора
    wa_gateway = _wa_token_ok(token)
    if not wa_gateway and not _token_ok(token):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return
    await websocket.accept()
    _ensure_tables()
    gateway_id = gateway or (settings.WA_CALL_GATEWAY_DEFAULT_ID if wa_gateway else settings.SIP_GATEWAY_DEFAULT_ID)

    async def reject(reason: str) -> None:
        logger.warning(f"[SIP-MEDIA] call {call_id} rejected: {reason}")
        try:
            await websocket.send_text(json.dumps({"type": "hangup", "reason": reason}))
            await websocket.close()
        except Exception:
            pass

    # 1. Первое сообщение — "start"
    try:
        first = await asyncio.wait_for(websocket.receive_text(), timeout=10)
        start_received_at = time.time()
        start = json.loads(first)
        if start.get("type") != "start":
            raise ValueError("first message is not start")
    except Exception as exc:
        await reject(f"bad_start: {exc}")
        return

    try:
        call_uuid = uuid.UUID(call_id)
    except ValueError:
        await reject("bad_call_id")
        return

    direction = start.get("direction") or "inbound"
    did = str(start.get("did") or "")
    caller = str(start.get("caller") or "")
    channel = "whatsapp" if (wa_gateway or start.get("channel") == "whatsapp") else "phone"
    # Частота линии из start: мост SIP — 8 кГц, шлюз WhatsApp — 16 кГц (широкая полоса)
    try:
        line_rate = int(((start.get("format") or {}).get("sample_rate")) or 8000)
    except (TypeError, ValueError):
        line_rate = 8000
    if line_rate not in (8000, 16000):
        await reject(f"bad_sample_rate: {line_rate}")
        return

    # 2. Строка звонка и номер
    number: Optional[SipPhoneNumber] = None
    if channel == "whatsapp":
        # Строку заводит бэкенд заранее: входящему — решение accept (wa_call_service.decide_inbound),
        # исходящему — очередь. Номера sip_phone_numbers у WhatsApp нет — его место занимает аккаунт.
        from backend.services import wa_call_service
        call = db.get(SipCall, call_uuid)
        if call is None or not wa_call_service.is_whatsapp_call(call) or not wa_gateway:
            await reject("unknown_call")
            return
        number = wa_call_service.line_for_call(db, call)
        if call.direction == "inbound" and caller and not call.caller:
            call.caller = normalize_sip_number(caller) or caller
            db.commit()
        direction = call.direction
    elif direction == "inbound":
        number = SipGatewayService.find_number(db, did)
        if number is None:
            await reject("unknown_number")
            return
        call = SipGatewayService.get_or_create_inbound_call(
            db, call_id=call_uuid, gateway_id=gateway_id, did=did, caller=caller, number=number,
        )
        if call.assistant_id is None and number.assistant_id is not None:
            call.assistant_type = number.assistant_type
            call.assistant_id = number.assistant_id
            call.user_id = number.user_id
            db.commit()
    else:
        call = db.get(SipCall, call_uuid)
        if call is None:
            await reject("unknown_call")
            return
        if call.phone_number_id:
            number = db.get(SipPhoneNumber, call.phone_number_id)

    # Лимит входящих от одного номера в день (services/call_limits.py): сверх лимита агент трубку не берёт —
    # разговор не начинается, токены не тратятся. WhatsApp решается раньше, в wa_call_service.decide_inbound.
    if direction == "inbound" and channel == "phone" and call.assistant_id is not None:
        try:
            from backend.services import call_limits
            limit_agent = agent_voice_context.resolve_agent_for_voice(db, call.assistant_id)
            over = call_limits.inbound_over_limit(db, limit_agent, call.user_id, call.caller or caller,
                                                  exclude_id=call.id) if limit_agent is not None else None
        except Exception as exc:  # noqa: BLE001 — сбой проверки не рвёт звонок
            db.rollback()
            logger.warning(f"[SIP-MEDIA] call {call_id}: inbound limit check failed: {exc}")
            over = None
        if over:
            meta = dict(call.call_metadata or {})
            meta["rejected"] = "daily_limit"
            meta["rejected_note"] = over
            call.call_metadata = meta
            call.status = SipCallStatus.FAILED
            call.ended_at = datetime.utcnow()
            call.end_reason = "daily_limit"
            db.commit()
            logger.info(f"[SIP-MEDIA] call {call_id}: {over}")
            await reject("daily_limit")
            return

    if call.status != SipCallStatus.ANSWERED:
        call.status = SipCallStatus.ANSWERED
        call.answered_at = call.answered_at or datetime.utcnow()
        db.commit()

    # 3. Ассистент
    if not call.assistant_type or call.assistant_type not in SIP_SUPPORTED_ASSISTANT_TYPES:
        await reject("assistant_type_unsupported")
        return
    assistant = SipGatewayService.load_assistant(db, call.assistant_type, call.assistant_id)
    if assistant is None:
        await reject("assistant_not_found")
        return

    # 4. Подмена приветствия и контекста звонка в памяти, без записи в БД.
    #    expire_on_commit=False, чтобы коммиты внутри хендлера не перечитали объект из базы.
    db.expire_on_commit = False
    greeting = SipGatewayService.resolve_greeting(call, number, assistant, db)
    if greeting:
        set_committed_value(assistant, "greeting_message", greeting)
    context = SipGatewayService.call_context_text(call)

    # Карточка ElevenLabs на движке GPT-Live: звук идёт в реальном темпе, как у OpenAI —
    # адаптеру нужен тот же профиль (запас OUTBOUND_CUSHION_MS), приветствие приходит транскриптом.
    gpt_live = call.assistant_type == "eleven" and getattr(assistant, "voice_engine", None) == "gpt_live"
    # Карточка ElevenLabs на движке Gemini Live: звук Gemini 16 кГц на вход, как у Gemini-ассистентов,
    # приветствие и реплики приходят транскриптом
    gemini_live = call.assistant_type == "eleven" and getattr(assistant, "voice_engine", None) == "gemini_live"

    # Знания агента в промпт звонка (ветка 1610-kb-calls). Раньше здесь
    # дописывался только контекст, и голосовая модель шла в звонок, не зная ни
    # компании, ни базы знаний, ни цен: 1535 символов против 11619 у
    # оркестратора. Теперь инструкции агента, пары «вопрос — ответ», короткие
    # секции, прайс и список материалов уходят в промпт — ответ без вызова
    # функции стоит 0 с вместо ≈4 с на поход в делегирующий бэкенд.
    # Подмена в памяти: в карточке голоса промпт остаётся общим.
    # Знания — добавка к разговору, а не его условие: любой сбой здесь (база,
    # схема, сеть) не должен рвать звонок сразу после «ответил». Тогда агент
    # идёт на линию с обычным промптом карточки, а причина попадает в журнал.
    base_prompt = (getattr(assistant, "system_prompt", None) or "").strip()
    agent_cfg = None
    kb_stats: Dict[str, int] = {}
    kb_error: Optional[str] = None
    client_note: Optional[str] = None   # узнан ли клиент и дошла ли его история до модели (строка журнала звонка)
    prompt = f"{base_prompt}\n\n[Контекст звонка] {context}".strip()
    try:
        agent_cfg = agent_voice_context.resolve_agent_for_voice(db, assistant.id)
        # Распознавание клиента на звонке с незнакомого номера (ветка 1810-anri-sales-logic):
        # если номер не наш контакт, но за последний час писали / звонили похожие
        # клиенты — подсказываем модели список имён и ниш, чтобы после «как вас зовут?»
        # она состыковала собеседника с его контактом в CRM.
        # Этап 3 — память клиента между каналами. Входящий с ИЗВЕСТНОГО номера:
        # поднимаем карточку + единую межканальную историю и продолжаем с места
        # («я вас помню»). Входящий с НЕЗНАКОМОГО: прежняя подсказка со списком
        # недавних контактов (может звонить кто-то из них с другого номера).
        # Эти случаи взаимоисключающие по совпадению номера.
        # Ветка 2110-client-memory: знакомым считается и второй номер карточки, а с
        # незнакомого номера голосовой агент узнаёт клиента функцией find_client.
        inbound_hint = SipGatewayService.inbound_known_contact_block(call, agent_cfg, db)
        unknown_caller = False
        if inbound_hint:
            assistant.greeting_known_client = True  # не колонка: приветствие знакомому — по имени, без представления
            client_note = (f"Клиент узнан по номеру в CRM: карточка и история общения ушли агенту в начало разговора "
                           f"({len(inbound_hint)} симв.)")
        if not inbound_hint:
            inbound_hint = SipGatewayService.inbound_recent_contacts_hint(call, agent_cfg, db)
            unknown_caller = bool(inbound_hint)
            if direction == "inbound" and agent_cfg is not None:
                client_note = ("Номер не найден в CRM — агент спросит имя и поищет клиента (find_client)" if unknown_caller
                               else "Номер не найден в CRM и недавних клиентов нет — для агента это новый клиент")
        # Подсказка про материалы — раньше истории клиента: при нехватке места история
        # обрезается с конца (agent_voice_context.build_call_system_prompt)
        followup_hint = SipGatewayService.messenger_followup_hint(agent_cfg, db)
        enriched_context = "\n\n".join(p for p in (context, followup_hint, inbound_hint) if p)
        prompt, kb_stats = agent_voice_context.build_call_system_prompt(
            db, assistant, agent_cfg, call_context=enriched_context,
            # Голосовой слой GPT-Live видит только начало промпта — остальное
            # доступно лишь делегирующему бэкенду, то есть снова через функцию.
            max_chars=LIVE_VOICE_INSTRUCTIONS_MAX_CHARS if gpt_live else None,
        )
        set_committed_value(assistant, "system_prompt", prompt)
        # Функции знаний — ЖИВЬЁМ по текущему состоянию базы, а не из хранимой
        # колонки functions: реактивный пересчёт в api/agent.py срабатывает только
        # при правке базы ЧЕРЕЗ кабинет, и карточка с историей до этой ветки (или
        # отредактированная в обход кабинета) так и остаётся со старым
        # search_pinecone. На живом звонке 16.10.2026 это и произошло — агент ушёл
        # на звонок со старым набором функций, хотя база уже была заполнена.
        agent_voice_context.apply_live_kb_functions(db, assistant, agent_cfg)
        # Узнавание клиента — только на входящем с незнакомого номера.
        agent_voice_context.apply_live_client_functions(assistant, unknown_caller)
    except Exception as exc:
        kb_error = f"{type(exc).__name__}: {exc}"
        logger.error(f"[SIP-MEDIA] call {call_id}: знания агента не подмешаны, звонок идёт без них: {exc}",
                     exc_info=True)
        # Упавший запрос оставляет транзакцию Postgres в аварийном состоянии, и
        # следующий же коммит рвал бы звонок. Откат сбрасывает подмены в памяти
        # (rollback истекает все объекты), поэтому приветствие и промпт ставим заново.
        db.rollback()
        agent_cfg, kb_stats = None, {}
        if greeting:
            set_committed_value(assistant, "greeting_message", greeting)
        set_committed_value(assistant, "system_prompt", f"{base_prompt}\n\n[Контекст звонка] {context}".strip())
    # Онлайн-запись (ветка 1811-niche-admin-speed): у ниш с записью голосовой агент сам смотрит
    # свободное время и записывает клиента — функции включаются в памяти по профилю владельца.
    try:
        agent_voice_context.apply_live_booking_functions(db, assistant, getattr(assistant, "user_id", None))
    except Exception as exc:
        logger.warning(f"[SIP-MEDIA] call {call_id}: функции записи не включены: {exc}")
    # Заказ со звонка (05.12.2026): у ниш с заказами голосовой агент оформляет заказ сам (place_order).
    agent_voice_context.apply_live_order_functions(db, assistant, getattr(assistant, "user_id", None))
    assistant.telephony_mode = True  # не колонка: клиенты провайдеров включают телефонный профиль VAD
    # Не колонка: Fish/Eleven пишут диалог под session_id = id звонка — точная связь звонок ↔ реплики.
    assistant.sip_session_id = str(call.id)
    if call.assistant_type in ("fish", "eleven"):
        call.conversation_session_id = str(call.id)
        db.commit()

    adapter_profile = "openai" if gpt_live else ("gemini" if gemini_live else call.assistant_type)
    # GPT-Live на телефоне — в G.711 μ-law 8 кГц без пересчёта частоты (LIVE_PHONE_G711): профиль
    # адаптера и кодек клиента Live включаются вместе (assistant.live_phone_g711 читает хендлер)
    if channel == "whatsapp":
        # Широкая полоса: без телефонной обработки (G.711, срез ASR до 8 кГц, АРУ Gemini для линии оператора)
        assistant.line_wideband = True  # не колонка
        assistant.line_channel = "whatsapp"  # не колонка: кошелёк пишет канал whatsapp, без минуты оператора
    elif adapter_profile == "openai" and settings.LIVE_PHONE_G711 and G711_AVAILABLE:
        adapter_profile = "openai_g711"
        assistant.live_phone_g711 = True  # не колонка
    assistant.sip_direction = direction  # не колонка: автоответчик ищем только на исходящих

    # Стенограмма звонка целиком. Приветствие Fish/Eleven озвучивается без текстовых событий.
    transcript = CallTranscript()
    if call.assistant_type in ("fish", "eleven") and not gpt_live and not gemini_live:
        transcript.add_greeting(getattr(assistant, "greeting_message", None) or FISH_DEFAULT_GREETING)

    logger.info(
        f"[SIP-MEDIA] call {call_id} {direction}: did={call.did} caller={call.caller} to={call.to_number} "
        f"assistant={call.assistant_type}/{assistant.id}{' (gpt-live)' if gpt_live else (' (gemini-live)' if gemini_live else '')} "
        f"greeting={'yes' if greeting else 'no'}"
    )

    # 5. Журнал звонка (страница «Диалоги»): заводим до хендлера, чтобы его унаследовали все задачи
    #    звонка; сохраняем сами после хендлера, дописав итог звонка со стороны моста.
    call_log = CallLogRecorder(channel="phone")
    call_log.activate()
    call_log.sip_call_id = str(call_uuid)
    call_log.assistant_type = call.assistant_type
    call_log.assistant_id = str(assistant.id)
    phone = call.caller if direction == "inbound" else call.to_number
    call_log.meta.update({"phone": phone, "direction": direction, "did": call.did, "gateway": gateway_id,
                          "channel": channel})
    if channel == "whatsapp":
        meta = call.call_metadata or {}
        who = (meta.get("caller_name") or "") if direction == "inbound" else ""
        call_log.add("sip", "Звонок WhatsApp " + ("входящий от " if direction == "inbound" else "исходящий на ")
                     + (f"+{phone}" if phone else (meta.get("caller_jid") or "скрытого номера"))
                     + (f" ({who})" if who else "")
                     + f", номер агента +{call.did or '—'}, шлюз {gateway_id}, звук 16 кГц",
                     greeting="своё" if greeting else None)
        # Где теряется время до разговора: звонок начался → трубку взяли → звук пошёл к нам
        try:
            t_created, t_answered = float(start.get("created_at") or 0), float(start.get("answered_at") or 0)
            if t_created and t_answered and t_answered >= t_created:
                ring = t_answered - t_created
                media_wait = max(0.0, start_received_at - t_answered)
                prep = max(0.0, time.time() - start_received_at)
                call_log.add("sip", f"WhatsApp: от начала звонка до соединения {ring:.1f} с, от соединения до "
                                    f"сервера {media_wait:.1f} с, подготовка звонка (промпт, знания, клиент) "
                                    f"{prep:.1f} с",
                             level="warning" if (media_wait + prep) > 5 else "info")
        except (TypeError, ValueError):
            pass
    else:
        call_log.add("sip", f"Звонок {'входящий от' if direction == 'inbound' else 'исходящий на'} {phone or '—'}, "
                            f"наш номер {call.did or '—'}, шлюз {gateway_id}",
                     greeting="своё" if greeting else None)
    # Какой движок голоса реально обслуживает звонок (берётся из карточки в момент звонка)
    call_log.add("session",
                 f"Движок голоса карточки «{getattr(assistant, 'name', '')}» ({str(assistant.id)[:8]}): "
                 f"{getattr(assistant, 'voice_engine', None) or 'eleven'}"
                 + (f", голос {getattr(assistant, 'live_voice', None)}" if (gpt_live or gemini_live) else ""))
    # Что агент знает наизусть в этом звонке: владельцу видно, доехали ли
    # знания до модели, без чтения логов сервера.
    if gpt_live and LIVE_VOICE_INSTRUCTIONS_MAX_CHARS < 20000:
        call_log.add("kb", f"Лимит промпта голоса {LIVE_VOICE_INSTRUCTIONS_MAX_CHARS} символов мал (норма 24000): "
                           f"знания агента не помещаются. Удалите переменную LIVE_VOICE_INSTRUCTIONS_MAX_CHARS "
                           f"в Render — по умолчанию стоит нужное значение", level="warning")
    if client_note:
        call_log.add("kb", client_note)
    if kb_error:
        call_log.add("kb", f"Знания агента не подмешаны, звонок идёт без них: {kb_error}", level="error")
    elif agent_cfg is not None and kb_stats.get("dropped"):
        call_log.add(
            "kb",
            f"Знания НЕ влезли в промпт звонка: промпт карточки {kb_stats.get('base', 0)} симв. "
            f"+ контекст звонка {kb_stats.get('context', 0)} симв. при лимите {LIVE_VOICE_INSTRUCTIONS_MAX_CHARS} — "
            f"агент будет искать каждый ответ функцией; сократите дополнительные инструкции агента",
            level="warning", prompt_chars=len(prompt),
        )
    elif agent_cfg is not None:
        call_log.add(
            "kb",
            "Знания в промпте: "
            + (", ".join(f"{name} {size} симв." for name, size in (
                ("о компании", kb_stats.get("company", 0)),
                ("вопрос-ответ и секции", kb_stats.get("knowledge", 0)),
                ("прайс", kb_stats.get("price", 0)),
                ("материалы", kb_stats.get("files", 0)),
              ) if size) or "пусто — база знаний агента не заполнена"),
            prompt_chars=len(prompt),
            prompt_limit=LIVE_VOICE_INSTRUCTIONS_MAX_CHARS if gpt_live else None,
            trimmed="да" if kb_stats.get("trimmed") else None,
            context_clipped=kb_stats.get("context_clipped"),
        )
    # Цель звонка (27.11.2026): к чему агент ведёт клиента — или предупреждение, что цели нет
    if agent_cfg is not None and not kb_error:
        if kb_stats.get("goal"):
            own = bool((getattr(agent_cfg, "voice_goal", None) or "").strip()) if isinstance(
                getattr(agent_cfg, "voice_goal", None), str) else False
            call_log.add("kb", "Цель звонка: " + ("своя (поле «Цель звонка» агента)" if own else "по нише бизнеса")
                         + " — агент ведёт разговор к результату")
        else:
            call_log.add("kb", "Цели звонка нет: ни поля «Цель звонка» у агента, ни ниши бизнеса — агент не знает, к "
                         "чему вести разговор. Заполните «Цель звонка» в инструкциях агента", level="warning")
    # Где инструкции владельца вредят звонку (места шаблона «<имя>», слишком длинный текст)
    for warning in agent_voice_context.instruction_warnings(agent_cfg):
        call_log.add("kb", warning, level="warning")

    # 6. Запуск браузерного хендлера через адаптер
    socket = HandlerSocket(websocket, adapter_profile, call_id, on_event=transcript.on_event,
                           line_rate=line_rate, channel=channel)
    socket.transcript = transcript   # голосовые функции записи: перенос/отмена — только после ответа клиента на итог
    socket.start()
    started_at = datetime.utcnow()
    handler = SIP_HANDLERS[call.assistant_type]
    # Длительность звонка из настроек агента (оператор / WhatsApp отдельно), 0 — без ограничения
    try:
        from backend.services import call_limits
        limit_sec = call_limits.max_seconds(agent_cfg, channel)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[SIP-MEDIA] call {call_id}: call time limit: {exc}")
        limit_sec = 0
    if limit_sec:
        call_log.add("session", f"Предел длительности звонка: {limit_sec // 60} мин "
                                f"({'WhatsApp' if channel == 'whatsapp' else 'обычный звонок'}, настройки агента)")
    watchdog = asyncio.create_task(_call_watchdog(socket, transcript, call_id, limit_sec,
                                                  outbound=direction == "outbound"))
    # Подготовка звонка (номер, ассистент, знания, клиент) закончена — соединение БД обратно в пул
    # (иначе оно «idle in transaction» весь звонок). Хендлер возьмёт его снова, если понадобится.
    release_connection(db, f"sip call {call_id}")
    try:
        await handler(socket, str(assistant.id), db)
    except Exception as exc:
        logger.error(f"[SIP-MEDIA] call {call_id}: handler crashed: {exc}", exc_info=True)
    finally:
        watchdog.cancel()
        await socket.finish()
        lat = socket.reply_latencies
        call_log.add(
            "sip",
            f"Звонок завершён: {'положил трубку абонент/мост' if socket.ended_by_bridge else 'завершил бэкенд'}"
            f", причина {socket.end_reason or '—'}; вход {socket.frames_in} кадров, "
            f"выход {socket.audio_bytes_out / socket.bytes_per_second:.1f} с звука, сбросов очереди {socket.barge_ins}"
            + (f", провалов звука агента {socket.underruns}" if getattr(socket, "underruns", 0) else ""),
            level="error" if socket.handler_error else "info",
            handler_error=str(socket.handler_error) if socket.handler_error else None,
            reply_latencies_s=", ".join(str(x) for x in lat[:30]) if lat else None,
        )
        try:
            path = socket.audio_path_summary()
            if path:
                call_log.add("diag", path[0], level="warning" if path[1] else "info")
            voice = socket.voice_summary()
            if voice:
                call_log.add("diag", voice[0], level="warning" if voice[1] else "info")
            for line in socket.stall_lines():
                call_log.add("diag", line, level="warning")
        except Exception as exc:  # диагностика не должна ломать завершение звонка
            logger.debug(f"[SIP-MEDIA] call {call_id}: audio path summary failed: {exc}")
        # Звонок c03e8773 (05.12.2026): клиент согласился с итогом заказа, агент сказал «заказ принят», а второй
        # вызов place_order не сделал. Код оформляет такой заказ сам — до разбора звонка, чтобы тот увидел заказ.
        try:
            from backend.functions.order_voice import finalize_call
            res = await asyncio.to_thread(finalize_call, str(getattr(socket, "call_id", "") or call_id), transcript)
            if res and res.get("line"):
                call_log.add("function", res["line"], level=res.get("level") or "info")
        except Exception as exc:
            logger.warning(f"[SIP-MEDIA] call {call_id}: order finalize failed: {exc}")
        if not call_log.session_id:
            # хендлер без журнала сессии (OpenAI / Gemini): привязываем к звонку
            call_log.session_id = f"sip:{call_uuid}"
        await call_log.save()
        # Гарантия видимости в «Диалогах»: eleven-звонок (каскад / GPT-Live / Gemini Live) должен оставить
        # карточку диалога, даже если хендлер не создал ни одной реплики (Gemini не соединился или молчал) —
        # иначе владелец не видит ни звонка, ни журнала с причиной. Своей сессией БД, под id журнала.
        # 15.11.2026, звонок bd6e2de4: эта пост-обработка (запись стенограммы, разметка диалогов, запуск PostCall)
        # шла синхронно в общем цикле воркера — сторож поймал замирание 1,8 с, пока на том же воркере шёл другой
        # звонок. Теперь — в отдельном потоке; сессия db здесь больше никем не используется.
        await asyncio.to_thread(_finish_call_sync, db, call, call_uuid, call_id, assistant, call_log.session_id,
                                socket, bool(gemini_live), transcript, started_at, number)


def _finish_call_sync(db, call, call_uuid, call_id, assistant, session_id, socket, gemini_live, transcript,
                      started_at, number) -> None:
    """Пост-обработка звонка (синхронная работа с БД) — вызывается в потоке, не в цикле звонков."""
    if call.assistant_type == "eleven":
        _ensure_eleven_dialog_row(str(assistant.id), session_id, socket, gemini_live)
    if True:
        # 7. Пост-обработка
        try:
            db.rollback()
            fresh = db.get(SipCall, call_uuid)
            if fresh is not None:
                fresh.transcript = transcript.finish()
                db.commit()
                tagged = SipGatewayService.tag_conversations(db, fresh, started_at)
                if fresh.status == SipCallStatus.ANSWERED and not socket.ended_by_bridge:
                    # Мост ещё пришлёт событие ended; если нет — закроем здесь
                    pass
                logger.info(
                    f"[SIP-MEDIA] call {call_id} finished: frames_in={socket.frames_in} deltas_out={socket.frames_out} "
                    f"audio_out={socket.audio_bytes_out / socket.bytes_per_second:.1f}s barge_ins={socket.barge_ins} "
                    f"reply_latencies={socket.reply_latencies} "
                    f"reason={socket.end_reason} tagged_conversations={tagged}"
                    + (f" handler_error={socket.handler_error}" if socket.handler_error else "")
                    + f" transcript_turns={len(fresh.transcript or [])}"
                )
                # Звонок агента обзвона (исходящий по задаче или входящий на номер агента) → PostCall
                AgentCallFinalizer.on_media_finished(db, fresh, number, transcript.has_user_speech)
        except Exception as exc:
            logger.warning(f"[SIP-MEDIA] call {call_id}: post-processing failed: {exc}")


def _ensure_eleven_dialog_row(assistant_id: str, session_id: str, socket, gemini: bool) -> None:
    """
    Если за eleven-звонок не записалось НИ ОДНОЙ реплики — создать пустую карточку диалога, чтобы звонок
    и его журнал были видны в «Диалогах». Своя сессия БД (сессию звонка мог испортить сбой). Идемпотентно:
    если реплики уже есть, ничего не делает.
    """
    if not session_id:
        return
    from backend.models.eleven_assistant import ElevenConversation
    db = SessionLocal()
    try:
        aid = uuid.UUID(str(assistant_id))
        exists = db.query(ElevenConversation.id).filter(
            ElevenConversation.assistant_id == aid, ElevenConversation.session_id == session_id
        ).first()
        if exists:
            return
        reason = socket.end_reason or "—"
        note = ("⚠ Звонок без диалога: Gemini Live не прислал ни речи, ни текста. "
                if gemini else "⚠ Звонок без диалога. ")
        db.add(ElevenConversation(assistant_id=aid, session_id=session_id, user_message="",
                                  assistant_message=note + f"Причина завершения: {reason}. Подробности — в журнале звонка."))
        db.commit()
        logger.info(f"[SIP-MEDIA] guaranteed eleven dialog row for session {session_id}")
    except Exception as exc:
        logger.warning(f"[SIP-MEDIA] ensure dialog row failed for {session_id}: {exc}")
        try:
            db.rollback()
        except Exception:
            pass
    finally:
        db.close()


# =============================================================================
# HTTP API
# =============================================================================


class SipNumberCreate(BaseModel):
    phone_number: str = Field(..., description="Номер от оператора, любой формат")
    label: Optional[str] = None
    user_id: Optional[str] = Field(None, description="Владелец (только для админа; по умолчанию текущий пользователь)")
    gateway_id: Optional[str] = None
    assistant_type: Optional[str] = None
    assistant_id: Optional[str] = None
    first_phrase: Optional[str] = None
    allow_outbound: bool = True


class SipNumberUpdate(BaseModel):
    label: Optional[str] = None
    assistant_type: Optional[str] = None
    assistant_id: Optional[str] = None
    # Привязка к агенту обзвона: ассистент берётся у агента. Пустая строка/None вместе
    # с пустыми assistant_* = отвязать номер.
    agent_config_id: Optional[str] = None
    first_phrase: Optional[str] = None
    allow_outbound: Optional[bool] = None
    is_active: Optional[bool] = None


class SipCallCreate(BaseModel):
    to: str = Field(..., description="Кому звоним, любой формат")
    caller_id: Optional[str] = Field(None, description="С какого нашего номера; по умолчанию первый доступный")
    assistant_type: Optional[str] = Field(None, description="openai | gemini | fish; по умолчанию как у номера")
    assistant_id: Optional[str] = None
    contact_name: Optional[str] = None
    custom_greeting: Optional[str] = None
    task_title: Optional[str] = None
    task_description: Optional[str] = None


def _validate_assistant(db: Session, current_user: User, assistant_type: Optional[str], assistant_id: Optional[str]) -> None:
    if assistant_type is None and assistant_id is None:
        return
    if assistant_type not in SIP_SUPPORTED_ASSISTANT_TYPES:
        raise HTTPException(status_code=400, detail=f"assistant_type must be one of {SIP_SUPPORTED_ASSISTANT_TYPES}")
    assistant = SipGatewayService.load_assistant(db, assistant_type, assistant_id)
    if assistant is None:
        raise HTTPException(status_code=404, detail="Assistant not found")
    if assistant.user_id != current_user.id and not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Assistant belongs to another user")


@router.get("/api/sip/numbers")
def list_numbers(
    all_users: bool = Query(False, alias="all"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    query = db.query(SipPhoneNumber)
    if not (all_users and current_user.is_admin):
        query = query.filter(SipPhoneNumber.user_id == current_user.id)
    rows = query.order_by(SipPhoneNumber.created_at.asc()).all()
    return {"numbers": [SipGatewayService.describe_number(db, n) for n in rows]}


@router.post("/api/sip/numbers", status_code=201)
async def create_number(
    body: SipNumberCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Только администратор добавляет номера оператора")
    digits = normalize_sip_number(body.phone_number)
    if len(digits) < 9:
        raise HTTPException(status_code=400, detail="Некорректный номер")
    if db.query(SipPhoneNumber).filter(SipPhoneNumber.phone_number == digits).first():
        raise HTTPException(status_code=409, detail="Номер уже добавлен")
    owner_id = current_user.id
    if body.user_id:
        try:
            owner_id = uuid.UUID(body.user_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Некорректный user_id")
        if db.get(User, owner_id) is None:
            raise HTTPException(status_code=404, detail="Пользователь не найден")
    _validate_assistant(db, current_user, body.assistant_type, body.assistant_id)
    number = SipPhoneNumber(
        user_id=owner_id,
        phone_number=digits,
        label=body.label,
        gateway_id=body.gateway_id or settings.SIP_GATEWAY_DEFAULT_ID,
        assistant_type=body.assistant_type,
        assistant_id=uuid.UUID(body.assistant_id) if body.assistant_id else None,
        first_phrase=body.first_phrase,
        allow_outbound=body.allow_outbound,
    )
    db.add(number)
    db.commit()
    db.refresh(number)
    return SipGatewayService.describe_number(db, number)


def _get_own_number(db: Session, current_user: User, number_id: str) -> SipPhoneNumber:
    try:
        nid = uuid.UUID(number_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Некорректный id")
    number = db.get(SipPhoneNumber, nid)
    if number is None or (number.user_id != current_user.id and not current_user.is_admin):
        raise HTTPException(status_code=404, detail="Номер не найден")
    return number


@router.patch("/api/sip/numbers/{number_id}")
async def update_number(
    number_id: str,
    body: SipNumberUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    number = _get_own_number(db, current_user, number_id)
    data = body.dict(exclude_unset=True)
    agent_id = data.pop("agent_config_id", None) or None
    if agent_id:
        # Привязка к агенту обзвона: ассистент копируется из агента.
        try:
            agent = db.get(AgentConfig, uuid.UUID(agent_id))
        except ValueError:
            agent = None
        if agent is None or (agent.user_id != current_user.id and not current_user.is_admin):
            raise HTTPException(status_code=404, detail="Агент не найден")
        try:
            SipGatewayService.bind_number_to_agent(number, agent)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        data.pop("assistant_type", None)
        data.pop("assistant_id", None)
    elif "assistant_type" in data or "assistant_id" in data:
        a_type = data.get("assistant_type", number.assistant_type)
        a_id = data.get("assistant_id", str(number.assistant_id) if number.assistant_id else None)
        if a_type is None and a_id is None:
            number.assistant_type = None
            number.assistant_id = None
        else:
            _validate_assistant(db, current_user, a_type, a_id)
            number.assistant_type = a_type
            number.assistant_id = uuid.UUID(a_id)
        # Прямая привязка к ассистенту (или отвязка) снимает привязку к агенту.
        number.agent_config_id = None
        data.pop("assistant_type", None)
        data.pop("assistant_id", None)
    for key, value in data.items():
        setattr(number, key, value)
    db.commit()
    db.refresh(number)
    return SipGatewayService.describe_number(db, number)


@router.delete("/api/sip/numbers/{number_id}")
async def delete_number(
    number_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Только администратор удаляет номера")
    number = _get_own_number(db, current_user, number_id)
    db.delete(number)
    db.commit()
    return {"success": True}


# =============================================================================
# Записи звонков от моста VPS
# =============================================================================

MAX_RECORDING_BYTES = 100 * 1024 * 1024  # ~7 ч MP3 32 кбит/с: больше не бывает, защита от мусора


@router.post("/api/sip/recordings/{call_id}")
async def upload_recording(call_id: str, request: Request, db: Session = Depends(get_db)):
    """
    Запись звонка от моста: тело — MP3 (или WAV, если на VPS нет lame).
    Авторизация — заголовок X-Gateway-Token = SIP_GATEWAY_TOKEN.

    Мост удаляет файл только после 200 или 404 с detail="call_not_found", остальные
    ответы (R2 не настроен, ошибка R2, 401) он повторяет позже — файл не теряется.
    Повторная загрузка того же звонка перезаписывает тот же ключ в R2.
    """
    if not (_token_ok(request.headers.get("x-gateway-token")) or _wa_token_ok(request.headers.get("x-gateway-token"))):
        raise HTTPException(status_code=401, detail="bad_token")
    try:
        call_uuid = uuid.UUID(call_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="call_not_found")
    _ensure_tables()
    call = db.get(SipCall, call_uuid)
    if call is None:
        raise HTTPException(status_code=404, detail="call_not_found")

    data = await request.body()
    if not data:
        raise HTTPException(status_code=400, detail="empty_body")
    if len(data) > MAX_RECORDING_BYTES:
        raise HTTPException(status_code=413, detail="too_large")

    from backend.services.r2_storage import R2StorageService
    if not R2StorageService.is_configured():
        logger.error(f"[SIP] recording {call_id}: R2 is not configured, the bridge will retry")
        raise HTTPException(status_code=503, detail="r2_not_configured")
    url = await R2StorageService.upload_call_recording(
        str(call.id), data, request.headers.get("content-type") or "audio/mpeg", when=call.created_at)
    if not url:
        raise HTTPException(status_code=502, detail="r2_upload_failed")

    call.recording_url = url
    # OpenAI/Gemini пишут диалог под своим session_id — связываем его со звонком,
    # чтобы запись нашлась в карточке диалога (Fish/Eleven связаны с самого начала).
    SipGatewayService.link_conversation_session(db, call)
    db.commit()
    logger.info(f"[SIP] recording {call_id}: {len(data) // 1024} KB saved")
    return {"ok": True, "url": url}


@router.get("/api/sip/calls")
def list_calls(
    limit: int = Query(50, ge=1, le=500),
    all_users: bool = Query(False, alias="all"),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    query = db.query(SipCall)
    if not (all_users and current_user.is_admin):
        query = query.filter(SipCall.user_id == current_user.id)
    rows = query.order_by(SipCall.created_at.desc()).limit(limit).all()
    return {"calls": [c.to_dict() for c in rows]}


@router.get("/api/sip/calls/{call_id}")
def get_call(
    call_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    try:
        call = db.get(SipCall, uuid.UUID(call_id))
    except ValueError:
        call = None
    if call is None or (call.user_id != current_user.id and not current_user.is_admin):
        raise HTTPException(status_code=404, detail="Звонок не найден")
    return call.to_dict()


@router.post("/api/sip/calls", status_code=201)
async def create_call(
    body: SipCallCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    """Ручной запуск исходящего звонка (тест или звонок из интерфейса)."""
    number = SipGatewayService.outbound_number_for_user(db, current_user.id, body.caller_id)
    if number is None:
        raise HTTPException(status_code=400, detail="Нет номера с разрешёнными исходящими")
    assistant_type = body.assistant_type or number.assistant_type
    assistant_id = body.assistant_id or (str(number.assistant_id) if number.assistant_id else None)
    if not assistant_type or not assistant_id:
        raise HTTPException(status_code=400, detail="Укажите ассистента или привяжите его к номеру")
    _validate_assistant(db, current_user, assistant_type, assistant_id)
    to_digits = normalize_sip_number(body.to)
    if len(to_digits) < 9:
        raise HTTPException(status_code=400, detail="Некорректный номер назначения")
    if not is_o_number(to_digits):
        raise HTTPException(
            status_code=400,
            detail="Исходящие возможны только на номера O! (префиксы " + ", ".join(O_MOBILE_PREFIXES) + ")",
        )
    metadata = {
        k: v for k, v in {
            "contact_name": body.contact_name,
            "custom_greeting": body.custom_greeting,
            "task_title": body.task_title,
            "task_description": body.task_description,
            "source": "api",
        }.items() if v
    }
    try:
        call = SipGatewayService.queue_outbound_call(
            db,
            user_id=current_user.id,
            to_number=to_digits,
            caller_number=number,
            assistant_type=assistant_type,
            assistant_id=assistant_id,
            metadata=metadata,
        )
    except ValueError as exc:  # номер не O! или пустой кошелёк
        raise HTTPException(status_code=400, detail=str(exc))
    return call.to_dict()


@router.post("/api/sip/calls/{call_id}/hangup")
async def hangup_call(
    call_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _ensure_tables()
    """Положить трубку. Работает, если шлюз подключён к этому воркеру; иначе звонок завершит сам ассистент."""
    try:
        call = db.get(SipCall, uuid.UUID(call_id))
    except ValueError:
        call = None
    if call is None or (call.user_id != current_user.id and not current_user.is_admin):
        raise HTTPException(status_code=404, detail="Звонок не найден")
    state = GATEWAYS.get(call.gateway_id)
    if call.status == SipCallStatus.QUEUED:
        call.status = SipCallStatus.FAILED
        call.end_reason = "cancelled"
        call.ended_at = datetime.utcnow()
        db.commit()
        return {"success": True, "cancelled": True}
    if not state:
        raise HTTPException(status_code=409, detail="Шлюз не подключён к этому воркеру, повторите запрос")
    ws: WebSocket = state.get("websocket")  # type: ignore[assignment]
    if ws is None:
        raise HTTPException(status_code=409, detail="Управляющий сокет недоступен")
    await ws.send_text(json.dumps({"type": "hangup", "call_id": str(call.id), "reason": "user_request"}))
    return {"success": True}


@router.get("/api/sip/gateways")
def list_gateways(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Admin access required")
    now = datetime.utcnow()
    since = now - timedelta(hours=24)
    stats = {
        "queued": db.query(SipCall).filter(SipCall.status == SipCallStatus.QUEUED).count(),
        "active": db.query(SipCall).filter(SipCall.status.in_([SipCallStatus.DIALING, SipCallStatus.ANSWERED])).count(),
        "completed_24h": db.query(SipCall).filter(SipCall.status == SipCallStatus.COMPLETED, SipCall.created_at >= since).count(),
        "failed_24h": db.query(SipCall).filter(SipCall.status == SipCallStatus.FAILED, SipCall.created_at >= since).count(),
    }
    gateways = [
        {k: v for k, v in g.items() if k != "websocket"} | {"seconds_since_seen": round(time.time() - g["last_seen"])}
        for g in GATEWAYS.values()
    ]
    return {"worker_pid": os.getpid(), "gateways_on_this_worker": gateways, "token_configured": bool(settings.SIP_GATEWAY_TOKEN), "stats": stats}
