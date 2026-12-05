# backend/websockets/handler_eleven.py
"""
Хендлер Eleven-ассистента: OpenAI Realtime (текст) + ElevenLabs (озвучка).

Тот же «половинный каскад», что у Fish (handler_fish.py): вся логика диалога —
FishVoiceSession, диалоговая модель — FishLLMClient, отличается только клиент
синтеза (ElevenTTSClient, Text-to-Dialogue WebSocket, Eleven v3) и таблицы
(eleven_assistant_configs / eleven_conversations).

Роут /ws/eleven/{assistant_id} (api/eleven_ws.py) и телефон через
SIP_HANDLERS["eleven"]. Протокол клиента — виджета (widget.js с
data-ws-path="/ws/eleven/"). Ключи серверные: OPENAI_API_KEY и ELEVENLABS_API_KEY.
Язык ответа берётся из карточки (по умолчанию кыргызский): ElevenLabs получает
language_code, диалоговой модели дописывается инструкция отвечать на этом языке.

По умолчанию (settings.ELEVEN_ASR_ENABLED) работает режим «ASR → текст»:
    звук абонента → Scribe Realtime (ASR + VAD, пауза ELEVEN_ASR_SILENCE_MS)
    → готовая фраза текстом → OpenAI Realtime (текст → текст) → ElevenLabs TTS.
Если Scribe не подключился, звонок идёт по прежней схеме (звук напрямую в OpenAI).

Карточка с voice_engine="gemini_live" обслуживается Google Gemini Live (handler_gemini_live.py).
Карточка с voice_engine="gpt_live" обслуживается OpenAI GPT-Live (run_gpt_live_session →
LiveVoiceSession из handler_live.py): речь в речь, голос live_voice, серверный OPENAI_API_KEY,
модель функций LIVE_DELEGATION_MODEL; диалоги — в eleven_conversations, журнал звонка — как у Eleven.
"""

import asyncio
import os

from backend.db.session import release_connection
import time
import traceback
import uuid
from collections import OrderedDict
from typing import Optional

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session

from backend.core.config import settings
from backend.core.logging import get_logger
from backend.models.eleven_assistant import (
    DEFAULT_ELEVEN_GREETING,
    ELEVEN_SAMPLE_RATE,
    VOICE_ENGINE_GEMINI_LIVE,
    VOICE_ENGINE_GPT_LIVE,
    ElevenAssistantConfig,
    ElevenConversation,
)
from backend.models.user import User
from backend.websockets.call_log import CallLogRecorder
from backend.websockets.eleven_tts_client import ElevenTTSClient
from backend.websockets.scribe_stt_client import ScribeSTTClient
from backend.websockets.openai_stt_client import OpenAISTTClient
from backend.websockets.yandex_stt_client import YandexSTTClient
from backend.websockets.google_stt_client import GoogleSTTClient, parse_credentials_json
from backend.websockets.chat_llm_client import ChatLLMClient
from backend.websockets.fish_llm_client import INPUT_RATE as LLM_INPUT_RATE, FishLLMClient
from backend.websockets.handler_fish import LOG_TAG, FishVoiceSession
from backend.websockets.handler_live import LIVE_AUDIO_RATE, LiveVoiceSession, live_media_options
from backend.websockets.live_client import LIVE_MODEL, LIVE_VOICES, OpenAILiveClient
from backend.websockets.wallet_meter import EMPTY_MESSAGE as WALLET_EMPTY_MESSAGE, WalletMeter
from backend.websockets.widget_guard import WidgetGuard

logger = get_logger(__name__)


def _log(message: str, level: str = "INFO") -> None:
    if level == "ERROR":
        logger.error(f"[ELEVEN] {message}")
    elif level == "WARNING":
        logger.warning(f"[ELEVEN] {message}")
    else:
        logger.info(f"[ELEVEN] {message}")


# Кэш синтезированного приветствия (PCM 24 кГц) по голосу, модели, языку, стабильности и тексту:
# со второго звонка приветствие звучит сразу при подъёме трубки, без ожидания ElevenLabs.
# Свой в каждом воркере Gunicorn; при смене текста/голоса ключ другой — запись пересоздаётся.
_GREETING_CACHE: "OrderedDict[tuple, bytes]" = OrderedDict()
# 03.12.2026: было 200 — до ~50 МБ звука на воркер, ×4 воркера; сервер падал по памяти (2 ГБ). 20 последних
# приветствий покрывают активные карточки, остальные синтезируются заново при первом звонке.
_GREETING_CACHE_MAX = int(os.getenv("ELEVEN_GREETING_CACHE_MAX", "20") or 20)


def _greeting_cache_key(assistant, tts, text: str) -> tuple:
    return (tts.voice_id, tts.model, tts.language, round(float(tts.stability or 0), 2), text)


def _apply_agent_knowledge(db: Session, assistant) -> None:
    """
    Дописать в промпт карточки знания агента обзвона, которому она принадлежит.

    Карточка без агента (отдельный ассистент ElevenLabs) остаётся как есть.
    Промпт читается один раз при создании клиента диалога, поэтому подмены в
    памяти достаточно; в базе промпт карточки не меняется.
    """
    try:
        from sqlalchemy.orm.attributes import set_committed_value
        from backend.services import agent_voice_context
        from backend.websockets.live_client import LIVE_VOICE_INSTRUCTIONS_MAX_CHARS

        agent = agent_voice_context.resolve_agent_for_voice(db, assistant.id)
        if agent is None:
            return
        gpt_live = (assistant.voice_engine or "") == VOICE_ENGINE_GPT_LIVE
        prompt, stats = agent_voice_context.build_call_system_prompt(
            db, assistant, agent,
            max_chars=LIVE_VOICE_INSTRUCTIONS_MAX_CHARS if gpt_live else None,
        )
        set_committed_value(assistant, "system_prompt", prompt)
        # Та же живая подстраховка, что в api/sip_gateway.py: функции знаний
        # пересчитываются по текущей базе, а не берутся из хранимой колонки.
        agent_voice_context.apply_live_kb_functions(db, assistant, agent)
        # Браузерный тест агента: владелец проверяет узнавание клиента
        # («я Айбек, писал вам вчера») без звонка с другого номера.
        agent_voice_context.apply_live_client_functions(assistant, True)
        agent_voice_context.apply_live_booking_functions(db, assistant, getattr(assistant, "user_id", None))
        agent_voice_context.apply_live_order_functions(db, assistant, getattr(assistant, "user_id", None))
        _log(f"знания агента {agent.id} в промпте: {stats.get('total', 0)} символов "
             f"(всего промпт {len(prompt)})")
    except Exception as e:
        # Знания не должны мешать разговору: без них агент просто беднее.
        _log(f"знания агента не подмешаны: {e}", "WARNING")


def _greeting_cache_put(key: tuple, pcm: bytes) -> None:
    if len(pcm) < ELEVEN_SAMPLE_RATE:  # меньше 0,5 с — что-то пошло не так, не кэшируем
        return
    _GREETING_CACHE[key] = pcm
    _GREETING_CACHE.move_to_end(key)
    while len(_GREETING_CACHE) > _GREETING_CACHE_MAX:
        _GREETING_CACHE.popitem(last=False)


async def _check_subscription(assistant) -> Optional[dict]:
    """Статус подписки владельца (None — проверка не нужна). Синхронная БД — в отдельном потоке,
    своей сессией, параллельно с подключениями к провайдерам."""
    if not assistant.user_id:
        return None

    def run() -> Optional[dict]:
        from backend.db.session import SessionLocal
        from backend.services.user_service import UserService
        db = SessionLocal()
        try:
            user = db.query(User).filter(User.id == assistant.user_id).first()
            if not user or user.is_admin or user.email == "amanat.aichat@gmail.com":
                return None
            return asyncio.run(UserService.check_subscription_status(db, str(user.id)))
        finally:
            db.close()

    try:
        return await asyncio.to_thread(run)
    except Exception as exc:
        _log(f"subscription check failed: {exc}", "WARNING")
        return None  # звонок важнее: при сбое проверки не обрываем


_tables_ready = False


def _ensure_tables() -> None:
    """Создать eleven_* таблицы, если их нет (страховка, как у Fish и SIP)."""
    global _tables_ready
    if _tables_ready:
        return
    try:
        from backend.models.base import Base
        from backend.db.session import engine  # общий пул (у models.base — отдельный движок)
        Base.metadata.create_all(
            engine, tables=[ElevenAssistantConfig.__table__, ElevenConversation.__table__], checkfirst=True,
        )
        _tables_ready = True
    except Exception as exc:
        _log(f"ensure tables failed: {exc}", "ERROR")


async def handle_eleven_websocket_connection(websocket: WebSocket, assistant_id: str, db: Session) -> None:
    """Точка входа для /ws/eleven/{assistant_id} и для SIP-адаптера."""
    LOG_TAG.set("ELEVEN")  # логи FishVoiceSession в этой задаче помечаются как Eleven
    if CallLogRecorder.current() is None:  # виджет; у звонка журнал заводит SIP-роут
        CallLogRecorder(channel="widget").activate()
    client_id = str(uuid.uuid4())
    guard: Optional[WidgetGuard] = None
    meter: Optional[WalletMeter] = None
    await websocket.accept()
    _ensure_tables()

    async def fail(code: str, message: str, ws_code: int = 1008) -> None:
        _log(f"{code}: {message} (assistant {assistant_id})", "WARNING")
        try:
            await websocket.send_json({"type": "error", "error": {"code": code, "message": message}})
            await websocket.close(code=ws_code)
        except Exception:
            pass

    try:
        try:
            assistant_uuid = uuid.UUID(str(assistant_id))
        except ValueError:
            await fail("assistant_not_found", "Assistant not found")
            return
        assistant = db.query(ElevenAssistantConfig).filter(ElevenAssistantConfig.id == assistant_uuid).first()
        if not assistant:
            await fail("assistant_not_found", "Assistant not found")
            return
        if not assistant.is_active:
            await fail("assistant_inactive", "Assistant is inactive")
            return

        # Знания агента в промпт (ветка 1610-kb-calls). На звонке это делает
        # SIP-роут (api/sip_gateway.py) — там же, где дописывается контекст
        # звонка; здесь закрыт браузерный тест, чтобы владелец проверял базу
        # знаний кнопкой в кабинете, не набирая номер. Подмена только в памяти.
        if not getattr(assistant, "telephony_mode", False):
            _apply_agent_knowledge(db, assistant)

        # Минуты разговора оплачиваются из кошелька владельца (сом): пустой кошелёк — не начинаем
        voice_engine = assistant.voice_engine or ""
        engine = ("gpt_live" if voice_engine == VOICE_ENGINE_GPT_LIVE
                  else "gemini_live" if voice_engine == VOICE_ENGINE_GEMINI_LIVE else "eleven")
        # Звонок WhatsApp: оператора нет — минута без надбавки за исходящий, канал в истории кошелька «whatsapp»
        wa_line = getattr(assistant, "line_channel", None) == "whatsapp"
        meter = WalletMeter(assistant.user_id, engine, str(assistant.id), bool(getattr(assistant, "telephony_mode", False)),
                            outbound=getattr(assistant, "sip_direction", None) == "outbound" and not wa_line,
                            channel="whatsapp" if wa_line else None)
        if not await meter.prepare():
            await fail("WALLET_EMPTY", WALLET_EMPTY_MESSAGE)
            return
        # Виджет (сайт, тест в кабинете): предел длины и тишины — забытая вкладка не тарифицируется часами
        # (widget_guard.py). У телефона свой сторож в SIP-роуте.
        if not getattr(assistant, "telephony_mode", False):
            guard = WidgetGuard(websocket, f"assistant {assistant.id}")
            websocket = guard
            guard.start()
        if engine == "gpt_live":
            await run_gpt_live_session(websocket, assistant, db, client_id, fail, meter)
            return
        if engine == "gemini_live":
            # Импорт здесь: handler_gemini_live сам берёт _check_subscription из этого модуля
            from backend.websockets.handler_gemini_live import run_gemini_live_session
            await run_gemini_live_session(websocket, assistant, db, client_id, fail, meter)
            return
        if not (assistant.voice_id or "").strip():
            await fail("voice_not_set", "У агента не выбран голос")
            return

        if not settings.OPENAI_API_KEY:
            await fail("openai_not_configured", "OPENAI_API_KEY is not configured on the server", 1011)
            return
        if not settings.ELEVENLABS_API_KEY:
            await fail("elevenlabs_not_configured", "ELEVENLABS_API_KEY is not configured on the server", 1011)
            return

        telephony = bool(getattr(assistant, "telephony_mode", False))
        # Узкая полоса — только линия оператора (8 кГц). Звонок WhatsApp идёт широкой полосой (16 кГц):
        # распознавание получает полный звук, как в виджете.
        narrowband = telephony and not getattr(assistant, "line_wideband", False)
        user_agent = ""
        try:
            user_agent = websocket.headers.get("user-agent", "")
        except Exception:
            pass
        t_start = time.monotonic()

        # Клиенты создаются без сети, подключаются параллельно (раньше — по очереди, ~3,5 с до
        # приветствия). Приветствие звучит, как только готов ElevenLabs (или сразу — из кэша),
        # не дожидаясь Scribe и OpenAI.
        use_asr = settings.ELEVEN_ASR_ENABLED
        use_chat = use_asr and "realtime" not in (settings.ELEVEN_TEXT_LLM_MODEL or "")
        if use_chat:
            if settings.ELEVEN_TEXT_LLM_PROVIDER == "openrouter" and settings.OPENROUTER_API_KEY:
                llm = ChatLLMClient(settings.OPENROUTER_API_KEY, assistant, client_id, db, user_agent,
                                    telephony=telephony, conversation_model=ElevenConversation, label="ELEVEN-LLM",
                                    provider="openrouter", model=settings.ELEVEN_TEXT_LLM_MODEL,
                                    route=[x.strip() for x in (settings.ELEVEN_TEXT_LLM_ROUTE or "").split(",")])
            else:
                model = settings.ELEVEN_TEXT_LLM_MODEL if settings.ELEVEN_TEXT_LLM_PROVIDER == "openai" else "gpt-5.6-luna"
                llm = ChatLLMClient(settings.OPENAI_API_KEY, assistant, client_id, db, user_agent, telephony=telephony,
                                    conversation_model=ElevenConversation, label="ELEVEN-LLM", model=model)
        else:
            llm = FishLLMClient(settings.OPENAI_API_KEY, assistant, client_id, db, user_agent, telephony=telephony,
                                conversation_model=ElevenConversation, label="ELEVEN-LLM", text_input=use_asr)
        session = FishVoiceSession(websocket, assistant, llm, None, db, client_id, provider="eleven")
        tts = ElevenTTSClient(
            settings.ELEVENLABS_API_KEY, assistant, ELEVEN_SAMPLE_RATE,
            on_audio=session.on_tts_audio,
            on_speech_started=session.on_tts_speech_started,
            on_speech_ended=session.on_tts_speech_ended,
            label=client_id[:8],
        )
        session.tts = tts
        asr_language = (assistant.language or "").strip().lower()
        # «none» — без второго языка (в Render пустое значение переменной задать нельзя)
        asr_secondary = [x.strip().lower() for x in (settings.ELEVEN_ASR_SECONDARY_LANGUAGES or "").split(",")
                         if x.strip() and x.strip().lower() not in ("none", "-", "off")]

        def make_scribe():
            # Телефон: Scribe получает родные 8 кГц (SIP-адаптер отдаёт 24 кГц — сессия пересчитает обратно)
            return ScribeSTTClient(
                settings.ELEVENLABS_API_KEY, language=asr_language,
                sample_rate=8000 if (narrowband and settings.ELEVEN_ASR_PHONE_8K) else LLM_INPUT_RATE,
                silence_ms=settings.ELEVEN_ASR_SILENCE_MS, label=client_id[:8], secondary_languages=asr_secondary,
            )

        def make_openai_stt():
            return OpenAISTTClient(
                settings.OPENAI_API_KEY, language=asr_language, silence_ms=settings.ELEVEN_ASR_SILENCE_MS,
                label=client_id[:8], secondary_languages=asr_secondary,
                model=settings.ELEVEN_ASR_OPENAI_MODEL, delay=settings.ELEVEN_ASR_OPENAI_DELAY,
            )

        def make_yandex():
            return YandexSTTClient(
                settings.YANDEX_SPEECHKIT_API_KEY, settings.YANDEX_FOLDER_ID,
                languages=[x.strip() for x in (settings.YANDEX_STT_LANGUAGES or "").split(",") if x.strip()],
                sample_rate=8000 if narrowband else 16000, silence_ms=settings.ELEVEN_ASR_SILENCE_MS,
                model=settings.YANDEX_STT_MODEL, label=client_id[:8],
            )

        def make_google():
            return GoogleSTTClient(
                credentials_info=parse_credentials_json(settings.GOOGLE_SPEECH_CREDENTIALS_JSON),
                api_key=settings.GOOGLE_SPEECH_API_KEY, project_id=settings.GOOGLE_SPEECH_PROJECT_ID,
                location=settings.GOOGLE_SPEECH_LOCATION,
                languages=[x.strip() for x in (settings.GOOGLE_STT_LANGUAGES or "").split(",") if x.strip()],
                sample_rate=8000 if narrowband else 16000, silence_ms=settings.ELEVEN_ASR_SILENCE_MS,
                model=settings.GOOGLE_STT_MODEL, endpointing=settings.GOOGLE_STT_ENDPOINTING,
                denoise=settings.GOOGLE_STT_DENOISE,
                phrases=[x.strip() for x in (settings.GOOGLE_STT_PHRASES or "").split(",") if x.strip()],
                commit_hold_ms=settings.GOOGLE_STT_COMMIT_HOLD_MS, label=client_id[:8],
            )

        async def connect_stt():
            """Основной движок распознавания, при сбое — следующий. None — ни один не подключился."""
            order = {
                "yandex": [make_yandex, make_scribe],
                "google": [make_google, make_yandex, make_scribe],
                "openai": [make_openai_stt, make_scribe],
            }.get(settings.ELEVEN_ASR_PROVIDER, [make_scribe, make_openai_stt])
            for make in order:
                client = make()
                if await client.connect():
                    return client
                _log(f"ASR {type(client).__name__} unavailable ({client.fatal_error or 'connect failed'})", "WARNING")
            return None

        timings: dict = {}

        async def timed(name, coro):
            t0 = time.monotonic()
            try:
                return await coro
            finally:
                timings[name] = int((time.monotonic() - t0) * 1000)

        async def tts_connect() -> bool:
            try:
                await tts.connect()
                return True
            except Exception as exc:
                _log(f"ElevenLabs connect failed: {exc}", "ERROR")
                return False

        tts_task = asyncio.create_task(timed("ElevenLabs", tts_connect()))
        stt_task = asyncio.create_task(timed("распознавание", connect_stt())) if use_asr else None
        llm_task = asyncio.create_task(timed("LLM", llm.connect())) if use_chat else None
        sub_task = asyncio.create_task(timed("подписка", _check_subscription(assistant)))

        async def abort(code: str, message: str, ws_code: int = 1011, payload: Optional[dict] = None) -> None:
            for t in (tts_task, stt_task, llm_task, sub_task):
                if t and not t.done():
                    t.cancel()
            if stt_task is not None and stt_task.done() and not stt_task.cancelled() and stt_task.result():
                try:
                    await stt_task.result().close()
                except Exception:
                    pass
            for c in (tts, llm):
                if c is not None:
                    try:
                        await c.close()
                    except Exception:
                        pass
            if payload:
                try:
                    await websocket.send_json(payload)
                    await websocket.close(code=1008)
                except Exception:
                    pass
            else:
                await fail(code, message, ws_code)

        # Приветствие: готовая запись из кэша звучит сразу (подписка проверяется параллельно и
        # оборвёт звонок, если истекла); иначе — как только подключён ElevenLabs
        greeting_text = (assistant.greeting_message or DEFAULT_ELEVEN_GREETING).strip()
        cache_key = _greeting_cache_key(assistant, tts, greeting_text)
        session.on_greeting_audio = lambda pcm: _greeting_cache_put(cache_key, pcm)
        cached = _GREETING_CACHE.get(cache_key)
        greet_task = None
        if cached and greeting_text:
            greet_task = asyncio.create_task(session.play_cached_greeting(cached))

        sub = await sub_task
        if sub is not None and not sub.get("active"):
            if greet_task is not None:
                greet_task.cancel()
            code = "TRIAL_EXPIRED" if sub.get("is_trial") else "SUBSCRIPTION_EXPIRED"
            msg = "Ваш пробный период истек" if sub.get("is_trial") else "Ваша подписка истекла"
            await abort(code, msg, payload={"type": "error", "error": {
                "code": code, "message": msg, "subscription_status": sub, "requires_payment": True}})
            return

        if not await tts_task:
            await abort("elevenlabs_connection_failed", "Voice engine connection failed")
            return
        if greet_task is None and use_chat and greeting_text:
            await session.greet()  # история чат-модели локальная — приветствие можно положить до подключения
        greeting_at = int((time.monotonic() - t_start) * 1000)

        stt = await stt_task if stt_task is not None else None
        if use_asr and stt is None:
            _log(f"ASR unavailable, session {client_id} uses audio input in OpenAI Realtime", "WARNING")
        if use_chat and stt is None:
            # Без распознавания текстовой модели нечего слушать — прежняя схема: звук в OpenAI Realtime
            if llm_task is not None:
                llm_task.cancel()
            await llm.close()
            llm = FishLLMClient(settings.OPENAI_API_KEY, assistant, client_id, db, user_agent, telephony=telephony,
                                conversation_model=ElevenConversation, label="ELEVEN-LLM", text_input=False)
            session.llm = llm
            session.call_log.session_id = llm.session_id
            llm_task = None
            use_chat = False
        if llm_task is not None:
            ok = await llm_task
        else:
            ok = await timed("LLM", llm.connect())
            if ok and session.greeting_started:
                await llm.add_assistant_message(greeting_text)  # приветствие уже прозвучало — в контекст
        if not ok:
            await abort("openai_connection_failed", "Voice engine connection failed")
            return
        if stt is not None:
            if not use_chat:
                llm.text_input = True
            session.attach_stt(stt)

        await websocket.send_json({
            "type": "connection_status",
            "status": "connected",
            "provider": "eleven",
            "message": "Connected: Voksy Voice",
            "asr": "scribe" if stt else None,
            "model": llm.model,
            "tts_model": tts.model,
            "voice_id": tts.voice_id,
            "language": tts.language,
            "functions_enabled": len(llm.enabled_functions),
            "client_id": client_id,
            "telephony": telephony,
            "greeting_message": assistant.greeting_message or DEFAULT_ELEVEN_GREETING,
        })
        session.call_log.meta.update({
            "llm_model": llm.model,
            "asr": (getattr(stt, "provider_label", None)
                    or f"Scribe Realtime ({stt.language or 'auto'}"
                       f"{'+' + ','.join(stt.secondary_languages) if stt.secondary_languages else ''}, "
                       f"{stt.sample_rate // 1000} кГц, пауза {stt.silence_ms} мс)") if stt
                   else "OpenAI audio (VAD + whisper)",
            "tts_model": tts.model,
            "voice_id": tts.voice_id,
            "language": tts.language,
            "telephony_profile": telephony,
        })
        session.call_log.add(
            "session",
            f"Сессия начата: {(type(stt).__name__.replace('STTClient', '') + ' → ') if stt else ''}OpenAI {llm.model} → ElevenLabs {tts.model}, язык {tts.language}. "
            f"Приветствие через {greeting_at} мс от начала сессии{' (из кэша)' if greet_task else ''}; подключения: "
            + ", ".join(f"{k} {v} мс" for k, v in timings.items()),
        )
        _log(f"session {client_id} started: assistant={assistant.id} '{assistant.name}' voice={tts.voice_id} "
             f"model={tts.model} lang={tts.language} telephony={telephony} "
             f"input={(getattr(stt, 'provider_label', None) or 'scribe asr') if stt else 'openai audio'} greeting_at={greeting_at}ms timings={timings}")

        meter.start(websocket)
        session.on_session_end = lambda: meter.finish(session.call_log.session_id or llm.session_id)
        release_connection(db, f"eleven {client_id}")  # разговор идёт без открытой транзакции
        await session.run()
        await meter.finish(session.call_log.session_id or llm.session_id)

    except WebSocketDisconnect:
        _log(f"client disconnected before start: {client_id}")
    except Exception as exc:
        _log(f"fatal: {exc}\n{traceback.format_exc()}", "ERROR")
        try:
            await websocket.send_json({"type": "error", "error": {"code": "server_error", "message": "Internal server error"}})
        except Exception:
            pass
    finally:
        if guard is not None:
            guard.stop()
        # Разговор упал с ошибкой посреди сессии — списание за прошедшие секунды всё равно делаем
        # (finish идемпотентен: обычный путь уже списал и второй раз ничего не произойдёт).
        if meter is not None and meter.started_at is not None:
            log = CallLogRecorder.current()
            try:
                await meter.finish(getattr(log, "session_id", None) if log is not None else None)
            except Exception as exc:
                _log(f"wallet finish on error failed: {exc}", "ERROR")


async def run_gpt_live_session(websocket: WebSocket, assistant: ElevenAssistantConfig, db: Session,
                               client_id: str, fail, meter: Optional[WalletMeter] = None) -> None:
    """
    Карточка ElevenLabs с движком GPT-Live: тот же протокол виджета, но вместо каскада
    ASR → текст → ElevenLabs говорит OpenAI GPT-Live (full-duplex). Сокет уже принят,
    журнал звонка заведён (виджет) или унаследован от SIP-роута.
    """
    if not settings.OPENAI_API_KEY:
        await fail("openai_not_configured", "OPENAI_API_KEY is not configured on the server", 1011)
        return
    telephony = bool(getattr(assistant, "telephony_mode", False))
    t_start = time.monotonic()

    sub_task = asyncio.create_task(_check_subscription(assistant))
    client = OpenAILiveClient(
        settings.OPENAI_API_KEY, assistant, client_id, db, audio_rate=LIVE_AUDIO_RATE,
        voice_override=assistant.live_voice, telephony=telephony,
        conversation_model=ElevenConversation,
        # у звонка диалог пишется под id звонка (SIP-роут связывает по нему звонок и реплики)
        dialog_session_id=getattr(assistant, "sip_session_id", None),
        greeting=assistant.greeting_message or DEFAULT_ELEVEN_GREETING,
        **live_media_options(assistant),
    )
    connect_task = asyncio.create_task(client.connect())

    sub = await sub_task
    if sub is not None and not sub.get("active"):
        connect_task.cancel()
        await asyncio.gather(connect_task, return_exceptions=True)
        await client._safe_close_ws()  # close() ждал бы session.closed, а события никто не читает
        code = "TRIAL_EXPIRED" if sub.get("is_trial") else "SUBSCRIPTION_EXPIRED"
        msg = "Ваш пробный период истек" if sub.get("is_trial") else "Ваша подписка истекла"
        try:
            await websocket.send_json({"type": "error", "error": {
                "code": code, "message": msg, "subscription_status": sub, "requires_payment": True}})
            await websocket.close(code=1008)
        except Exception:
            pass
        return
    if not await connect_task:
        await fail("openai_connection_failed", f"Failed to open {LIVE_MODEL} session", 1011)
        return
    connect_ms = int((time.monotonic() - t_start) * 1000)

    call_log = CallLogRecorder.current()
    if call_log is not None:
        call_log.session_id = client.dialog_session_id
        call_log.assistant_type = "eleven"
        call_log.assistant_id = str(assistant.id)
        call_log.meta.update({
            "assistant_name": assistant.name,
            "engine": "gpt_live",
            "llm_model": f"{client.model} + {client.delegation_model}",
            "voice": client.voice,
            "language": assistant.language,
            "telephony_profile": telephony,
        })
        if client.model_fallback_reason:
            call_log.add("session", f"Модель {LIVE_MODEL} не открылась на ключе — звонок идёт на {client.model}: "
                                    f"{client.model_fallback_reason}", level="warning")
        if getattr(client, "voice_fallback_reason", ""):
            call_log.add("session", f"Выбранный голос не сработал — звонок идёт голосом {client.voice}: "
                                    f"{client.voice_fallback_reason}", level="warning")
        if client.delegation_fallback_reason:
            call_log.add("session", f"Модель функций не открылась — звонок идёт на {client.delegation_model}: "
                                    f"{client.delegation_fallback_reason}", level="warning")
        call_log.add("session", f"Сессия начата: OpenAI {client.model} (речь в речь), голос {client.voice}, "
                                f"функции — {client.delegation_model}; подключение {connect_ms} мс",
                     functions=", ".join(client.enabled_functions) or None)
        if getattr(client, "prompt_style", "full") == "lean":
            call_log.add("session", "Слой платформы: короткий «живой» (LIVE_PROMPT_STYLE / LIVE_LEAN_USERS)")

    try:
        await _send_live_status(websocket, client, assistant, client_id, telephony)
    except Exception:
        # Браузер / мост отвалился в первые секунды: без этого сессия GPT-Live оставалась открытой (пинги
        # клиента держат её живой) и OpenAI считал минуты, которые никто не оплатит (аудит 05.12.2026).
        await client._safe_close_ws()
        raise
    _log(f"session {client_id} started on GPT-Live in {connect_ms}ms: assistant={assistant.id} '{assistant.name}' "
         f"voice={client.voice} telephony={telephony} functions={client.enabled_functions}")

    session = LiveVoiceSession(websocket, assistant, client, db, client_id, telephony=telephony,
                               assistant_type="eleven", call_log=call_log, default_greeting=DEFAULT_ELEVEN_GREETING)
    if meter is not None:
        meter.on_low = session.wrap_up_for_wallet if telephony else None
        meter.start(websocket)
        session.on_session_end = lambda: meter.finish(client.dialog_session_id)
    release_connection(db, f"eleven gpt-live {client_id}")  # разговор идёт без открытой транзакции
    await session.run()
    if meter is not None:
        await meter.finish(client.dialog_session_id)


async def _send_live_status(websocket, client, assistant, client_id: str, telephony: bool) -> None:
    await websocket.send_json({
        "type": "connection_status",
        "status": "connected",
        "provider": "eleven",
        "engine": "gpt_live",
        "transport": client.model,
        "model": client.model,
        "backend_model": client.delegation_model,
        "message": "Connected: Voksy Live (full-duplex)",
        "full_duplex": True,
        "audio_rate": client.io_rate,
        "voice": client.voice,
        "voices": LIVE_VOICES,
        "session_id": client.session_id,
        "client_id": client_id,
        "functions_enabled": len(client.enabled_functions),
        "telephony": telephony,
        "enable_vision": False,
        "greeting_message": assistant.greeting_message or DEFAULT_ELEVEN_GREETING,
    })
