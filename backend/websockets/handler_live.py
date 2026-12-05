# backend/websockets/handler_live.py
"""
Хендлер OpenAI-ассистентов на GPT-Live (gpt-live-1) — основной голосовой
транспорт OpenAI. Заменил handler_realtime_new (Realtime API, легаси).

Говорит с клиентом на протоколе виджета — том же, что handler_gemini и
handler_fish, поэтому обслуживает и браузерный виджет (/ws/{assistant_id},
/ws/demo), и телефонные звонки через SIP-шлюз (HandlerSocket в sip_media_adapter):

    клиент → {"type":"input_audio_buffer.append","audio":<b64 PCM16 24 кГц>}
    клиент ← {"type":"response.audio.delta","delta":<b64 PCM16 24 кГц>}
             assistant.speech.started / assistant.speech.ended (по потоку аудио)
             transcript.delta {role, delta}   — фрагменты стенограммы Live
             function_call.started / .executing / .completed / .error
             usage {seconds, context_usage_ratio}
             connection_status {..., full_duplex: true}

Чем отличается от Realtime-хендлера:
- Модель full-duplex: слушает и говорит одновременно, сама решает, когда
  говорить и когда замолчать. Событий VAD (speech.started, conversation.interrupted)
  нет — клиент должен стримить микрофон непрерывно, и во время речи ассистента
  тоже (виджет делает это в режиме full_duplex, телефония — всегда).
- Аудио от модели идёт в реальном темпе, а не быстрее реального времени:
  клиенту нужен небольшой буфер (виджет — 200 мс, SIP-адаптер — OUTBOUND_CUSHION_MS).
- Функции исполняет бэкенд-модель делегирования (delegation.responses) на том же
  ключе; вызовы приходят через клиент как live.function_call, исполняются общим
  execute_and_send_function_result (function_calls.py), результат уходит назад
  через client.send_function_result. hangup_call ловит SIP-адаптер по
  function_call.executing.
- Транскрипт приходит фрагментами без границ реплик; в conversations пишем
  пары (user, assistant) по окончании сессии (TranscriptCollector).
- Приветствие — session.instructions.append сразу после session.started.
- Vision (screen.context) недоступен: у gpt-live-1 нет входа изображений.

Тот же LiveVoiceSession обслуживает карточки ElevenLabs с движком GPT-Live
(voice_engine="gpt_live", вход — handler_eleven.run_gpt_live_session): серверный
ключ, диалоги в eleven_conversations, журнал звонка (call_logs) как у Eleven.
"""

import asyncio

from backend.db.session import release_connection
import base64
import os
import json
import re
import time
import traceback
import uuid
from typing import Any, Dict, List, Optional

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy.orm import Session
from websockets.exceptions import ConnectionClosed

from backend.core.config import settings
from backend.core.spawn import spawn
from backend.core.logging import get_logger
from backend.websockets.barge_in import BargeInDetector
from backend.websockets.echo_gate import ECHO_TAIL_SEC, LineEchoGate, update_floor
from backend.functions import normalize_function_name
from backend.models.assistant import AssistantConfig
from backend.models.conversation import Conversation
from backend.models.user import User
from backend.services.conversation_service import ConversationService
from backend.websockets.call_log import CallLogRecorder
from backend.websockets.handler_fish import _EventTap
from backend.websockets.function_calls import (
    async_save_to_google_sheets,
    execute_and_send_function_result,
)
from backend.websockets.live_client import audioop
from backend.websockets.live_client import (
    CALL_DECISION_TRIGGER, LIVE_MODEL, LIVE_VOICES, OpenAILiveClient, is_decision_error,
)
from backend.websockets.live_language import (
    LOCK_LOG, LanguageLock, is_kyrgyz_speech, lock_instruction, mentions_language, repeated_from_past_calls,
    reply_in_language,
)

logger = get_logger(__name__)

LIVE_AUDIO_RATE = 24000
DEFAULT_GREETING = "Здравствуйте! Чем я могу вам помочь?"
# Пауза в потоке output-аудио, после которой считаем, что ассистент договорил
# (у Live нет события «аудио закончилось»; паузы между фразами короче).
OUTPUT_IDLE_SEC = 1.0
# GPT-Live шлёт звук непрерывно, в паузах — тишиной (живой звонок 21.10.2026: «озвучено» 189 с из
# 198, «Ассистент начал говорить» один раз за звонок, задержка ответа не мерилась вовсе). Поэтому
# речью ассистента считаем только куски громче порога (RMS PCM16), паузы — тишиной.
VOICED_RMS = 200
# Задержка ответа по ЗВУКУ (07.11.2026): журнал считал её от прихода транскрипта клиента, а он приходит на
# 1–1,5 с позже конца речи — звонок 5bf12c2d: в журнале «средняя 806 мс», а по записи клиент ждал ответа
# 2–3 с. Теперь конец речи клиента — последний громкий кусок входящего звука (порог над шумом линии), пока
# ассистент молчит; транскрипт — запасной вариант.
INPUT_VOICED_RMS = 300
INPUT_FLOOR_FACTOR = 4.0
# Порог «медленного ответа» в диагностике (по звуку клиент слышит паузу уже от ~2 с)
SLOW_REPLY_MS = 2500
# Подавление эха и шума линии, пока агент говорит (телефон, LIVE_PHONE_ECHO_GATE) — общий с Gemini модуль
# echo_gate.py: тихий звук линии во время речи агента (эхо громкой связи, шум улицы) уходит в модель тишиной.
ECHO_GATE_ENABLED = bool(getattr(settings, "LIVE_PHONE_ECHO_GATE", True))
# Монолог: один ответ дольше этого — клиент перестаёт слушать (диагностика в журнале звонка)
LONG_REPLY_SEC = 15.0
# Приветствие ушло в session.start, но модель молчит дольше — дублируем старым путём
# (session.instructions.append): документация не гарантирует речь по session.input
GREETING_FALLBACK_SEC = 3.0

# Слова-паразиты ассистента: считаем за звонок и пишем в журнал, чтобы повторы были видны цифрой.
# Звонок 21.10.2026: «понял» ~10 раз за 4 минуты. Порог: с этого числа повторов — строка-предупреждение.
REPEAT_WORDS = {
    "понял": re.compile(r"\bпонял[аи]?\b|\bпонимаю\b", re.IGNORECASE),
    "угу": re.compile(r"\bугу\b|\bага\b", re.IGNORECASE),
    "хорошо": re.compile(r"\bхорошо\b", re.IGNORECASE),
    "ясно": re.compile(r"\bясно\b", re.IGNORECASE),
    "сейчас уточню/посмотрю": re.compile(
        r"\bсейчас\s+(?:уточню|посмотрю|прикин\w+|проверю)\b|\bдайте\s+(?:я\s+)?(?:уточню|проверю)\b",
        re.IGNORECASE),
    # Звонок af6e4d6a (10.11.2026): «Одну секунду.» трижды за 3,5 минуты — на вопросы, ответ на которые был в промпте
    "одну секунду/минутку": re.compile(
        r"\b(?:одну\s+|одна\s+)?секунд(?:у|очку)\b|\bодну\s+минут(?:у|очку)\b|\bминутк(?:у|очку)\b"
        r"|\bбир\s+(?:секунд|мүнөт)\w*",
        re.IGNORECASE),
    "түшүндүм/түшүнүктүү": re.compile(r"\bтүшүнд[үу]м\b|\bтүшүнүктүү\b", re.IGNORECASE),
}
REPEAT_WARN_AT = 3

# Защита от преждевременного hangup_call (звонок 25.10.2026): модель вызывала завершение, пока клиент
# ещё говорил. Без прощания и пока клиент не молчит дольше этого порога — завершение отклоняем.
HANGUP_GUARD_SILENCE_SEC = 6.0

# Native Decisions (триггер CALL_DECISION_TRIGGER): реакции на намерение и настроение клиента
DECISION_TRIGGERS = bool(getattr(settings, "LIVE_DECISION_TRIGGERS", True))
AMD_HANGUP = bool(getattr(settings, "LIVE_AMD_HANGUP", False))
AMD_WINDOW_SEC = 25.0       # автоответчик ищем только в начале исходящего звонка
# Живой звонок 21.10.2026 (сессия 46bb1565): 9 подсказок о настроении за 4 минуты, «confused»
# на обычной паузе раздумья — агент начал переспрашивать «вы про каталог спросили, верно?».
# Поэтому: «доволен» не подсказываем (агент и так тёплый), «запутался» — только если Decisions
# сказал это два раза подряд, и не чаще раза в 45 с.
# не чаще одной подсказки за столько секунд; раздражение важнее — ему интервал короче
MOOD_HINT_GAP_SEC = {"irritated": 15.0, "confused": 45.0}
MOOD_CONFIRM = {"confused": 2}  # сколько решений подряд нужно, чтобы поверить настроению
# Подсказки голосовой модели (session.thinking.append — не озвучиваются, влияют на манеру)
# 22.11.2026 (2211-live-kyrgyz): подсказки по ходу звонка — на английском и без готовых фраз. OpenAI: «The assistant may
# repeat information supplied through any of these events»; русские подсказки посреди кыргызского разговора тянули
# агента в русский и в заготовки (звонок a128fccf). Язык ответа — всегда язык разговора.
_HINT_LANG = " Reply in the language of the conversation (Russian or Kyrgyz), in your own words; never in English."
MOOD_HINTS = {
    "irritated": "The caller sounds irritated or impatient. Do not justify yourself or argue: acknowledge it calmly in "
                 "a few words, be even shorter and offer one clear next step." + _HINT_LANG,
    # Звонок a128fccf: «confused» сработал на каше расшифровки кыргызской речи — агент заново представился.
    "confused": "The caller may not have understood, or may be speaking another language. Do not repeat what you "
                "already said and do not introduce yourself again. If they speak Kyrgyz, answer in Kyrgyz. Otherwise "
                "say it more simply in one short sentence." + _HINT_LANG,
}
# Эмоциональные сигналы клиента (Decisions, вопрос caller_cue): живая реакция голосом на лету.
# Подсказка — не чаще CUE_HINT_GAP_SEC на один и тот же сигнал и CUE_ANY_GAP_SEC на любой.
# Звонок 27.10.2026 (f7cc4b4c): «говори медленнее и тише» в подсказке проседало голос почти до шёпота,
# а реакция начиналась поверх ещё говорящего клиента. Теперь: только слова, тот же ровный голос, после клиента.
# 14.11.2026 (1411-voice-lean): «тем же ровным голосом» убирало интонацию — эмоции звучали как текст. Теперь
# интонация меняется по ситуации, а голос (тембр, громкость) тот же: без шёпота и замедления, как в 27.10.2026.
CUE_HINTS = {
    "joke": "The caller is joking or laughing. When they finish, laugh along naturally and answer with a smile in your "
            "voice; one light friendly joke is fine, then back to business." + _HINT_LANG,
    "problem": "The caller is upset. When they finish, show warm, sincere sympathy in a sentence, no jokes (same voice, "
               "not quieter or slower), then briefly say how you can help." + _HINT_LANG,
    "good_news": "The caller shared good news. When they finish, be genuinely and warmly happy for them in a sentence, "
                 "then continue." + _HINT_LANG,
}

CUE_LOG = {"joke": "шутит / смеётся", "problem": "делится проблемой", "good_news": "хорошая новость"}
CUE_HINT_GAP_SEC = 40.0
CUE_ANY_GAP_SEC = 30.0
CUE_MAX_PER_CALL = 3  # больше — эмоции превращаются в театр
INTENT_HINTS = {
    # Звонок 25.10.2026 (043c4070): «…и вежливо попрощайся» → модель сразу вызвала hangup_call, пока клиент ещё
    # называл время. Звонок 07.11.2026 (5bf12c2d): «передам менеджеру», а потом снова «когда удобно» и поход к бэкенду.
    "call_back_later": "The caller is busy or asks to talk later. Stop your pitch. If no time was given, ask once for a "
                       "convenient time and channel (call or message); if it was given, confirm briefly without "
                       "repeating their words, and wait for the caller to say goodbye. Do not end the call while they "
                       "are still talking." + _HINT_LANG,
    "wants_human": "The caller asks for a real person or a meeting. Do not refuse, argue or go to the backend: in one "
                   "short sentence say a manager will get in touch (the system does it after the call). Ask for a time "
                   "only if not given yet, and only once. Keep helping with what you know. If they ask for someone "
                   "who speaks Kyrgyz or Russian, that is a language request: switch to that language yourself and do "
                   "not offer a manager." + _HINT_LANG,
}

INTENT_LOG = {
    "call_back_later": "Клиент занят, просит поговорить позже",
    "wants_human": "Клиент просит живого человека / менеджера",
}

# ── Перебивание и краткость держит код (27.11.2026, звонок f9b4a269) ──────────────────────────────────────
# Клиент говорил поверх агента ~45 с из 265 («азыр токто» — «стой», «үш порцияга» — «на три порции»), агент
# продолжал своё; четыре ответа длиннее 15 с; Decisions принял «азыр токтотосу» за прощание. OpenAI (live-prompting):
# модель может говорить и после перебивания, приложению — «mute or drop the output, discard locally queued audio,
# and send the corrective instruction»; инструкция по ходу разговора «can interrupt speech in progress».
HARD_BARGE_IN = bool(getattr(settings, "LIVE_PHONE_BARGE_IN", True))
BARGE_AUDIBLE_SEC = 0.6          # голос агента уходил в линию не дольше столько назад — значит, клиент его слышит
BARGE_RELEASE_CALLER_QUIET = 0.3  # звук агента снова пускаем: клиент молчит столько…
BARGE_RELEASE_MODEL_QUIET = 0.3   # …и модель после перебивания хоть раз замолчала на столько (старый ответ брошен)
BARGE_DROP_MAX_SEC = 8.0          # дольше не глушим: модель так и не уступила — пускаем со следующей паузы
# Поддакивание агента («ага», «ооба», «мм» поверх речи клиента — OpenAI: backchannel) — не повод останавливать агента:
# речь клиента считается перебиванием, только когда реплика агента звучит дольше этого (29.11.2026: живые «ага»
# включены в слой платформы, без этого каждое «ага» засчитывалось бы как перебивание и включало короткие ответы).
BACKCHANNEL_SEC = 0.8
BARGE_INSTRUCTIONS_MAX = 3        # первые перебивания — instructions.append (прерывает речь), дальше thinking
BARGE_HINT = ("The caller started talking over you, so your audio was cut off. Do not continue or repeat the answer "
              "you were giving; assume they did not hear the rest of it. Listen until they finish, then answer only "
              "what they said, in one or two short sentences." + _HINT_LANG)
BREVITY_HINT = ("The caller wants shorter answers. From now on keep each reply to one or two short sentences with one "
                "idea: no lists, no explanations they did not ask for, no recap. If they ask for details, give them in "
                "short pieces and let them react. Short does not mean passive: keep your warmth and keep leading the "
                "conversation, one short suggestion or one question at a time. Never announce it: do not say that you "
                "will be brief or short, just answer." + _HINT_LANG)
# Звонок e5e932f4: кошелёк кончился, и трубку положили посреди «Сейчас посмотрю». Теперь за ~35 с до конца
# баланса (wallet_meter.WRAP_UP_SEC) модель получает эту инструкцию и сама вежливо закругляется.
WALLET_WRAP_UP_HINT = ("The call must end in about half a minute for a technical reason. Finish naturally now: answer "
                       "the current question in one sentence, briefly tell the caller that you will continue in a "
                       "message or call back soon, say goodbye warmly. Do not start a new topic or a new search, do "
                       "not mention money, balance or the wallet." + _HINT_LANG)
BREVITY_REPLY_SEC = 14.0          # ответ длиннее — агент до конца звонка отвечает коротко
# Просьба замолчать / подождать / дать сказать (не прощание!). Ловим прямо на фрагменте речи клиента — быстрее
# Decisions. «Хватит» и «бир мүнөт» не берём: «хватит одной порции», «бир мүнөттө» — не про разговор.
_STOP_TALK_RE = re.compile(
    r"\bстоп\b|\bподожд(?:и|ите)\b|\bпогоди(?:те)?\b|\bдай(?:те)?\s+(?:мне\s+)?сказать\b|\bможно\s+я\s+скажу\b|"
    r"\b(?:вы\s+|ты\s+)?меня\s+не\s+слушае(?:те|шь)\b|\bне\s+перебивай(?:те)?\b|\bмного\s+говори(?:те|шь)\b|"
    r"\bтокто(?:ңуз\w*|гула|п\s+тур\w*|т\w*|чу)?\b|\bкүтө\s+тур\w*|\bкүтүп\s+тур\w*|\bмени\s+угу\w*|"
    r"\bкөп\s+сүйлөй\w*|\bсүйлөбөй\s+тур\w*",
    re.IGNORECASE)
# Ошибки Live, которые не надо показывать клиенту (ответы на наши служебные события)
_QUIET_ERROR_PREFIXES = ("instr_", "think_", "comm_", "mute_")

# Мёртвая тишина после обещания (звонок d639b60a, 05.12.2026): агент сказал «сейчас посчитаю сумму с доставкой и
# скажу» и замолчал на 22 с — к бэкенду не пошёл, клиент сам переспросил «сколько сумма?». Если агент говорил
# последним, без вопроса, а на линии DEAD_AIR_SEC тишины и бэкенд ничего не делает — одна подсказка модели: сделать
# обещанное сейчас (функция) или вести разговор дальше. Не больше DEAD_AIR_MAX за звонок. Только телефон.
DEAD_AIR_NUDGE = os.getenv("LIVE_DEAD_AIR_NUDGE", "true").lower() in ("1", "true", "yes")
DEAD_AIR_SEC = float(os.getenv("LIVE_DEAD_AIR_SEC", "6"))
DEAD_AIR_MAX = 2
DEAD_AIR_HINT = ("The line has been silent for several seconds after your last words, and the caller is waiting. If you "
                 "promised something that needs a function (for example the order total), delegate to the backend right "
                 "now; otherwise continue the conversation yourself with the next useful step. Do not apologize at "
                 "length and do not announce what you are going to do. Reply in the language of the conversation.")
# Потолок всплеска для пейсинга входящего аудио (секунды). OpenAI допускает всплески
# до 5 с на 1.2x реального темпа — держимся ниже порога.
AUDIO_BURST_CAP = 4.0

# Автозавершение звонка (только телефон): модель сама hangup_call вызывает не всегда
# (живой звонок 17.10.2026: клиент прощается — линия висит, пока он не положит трубку).
# После прощания (клиент или ассистент) и тишины хендлер сам шлёт call.hangup, SIP-адаптер
# кладёт трубку. Клиент заговорил после прощания — отмена, разговор продолжается.
AUTO_HANGUP = bool(getattr(settings, "LIVE_AUTO_HANGUP", True))
# Сколько клиент должен молчать после прощания, чтобы положить трубку. С запасом на то,
# чтобы ассистент успел договорить своё прощание (играет в реальном темпе ~3 с).
HANGUP_SILENCE_SEC = 4.0
# Ассистент тоже должен молчать: звук GPT-Live идёт в реальном темпе, последний голосовой кусок
# пришёл ≈ тогда же, когда его услышал клиент. Без этого условия «спасибо, хорошо» клиента
# посреди звонка и 4 с его молчания клали трубку, пока агент ещё договаривал ответ.
HANGUP_ASSISTANT_QUIET_SEC = 1.5
_FAREWELL_RE = re.compile(
    r"до\s*свидани|всего\s+доброго|всего\s+хорошего|хорошего\s+(?:вам\s+)?(?:дня|вечера)|до\s+встречи|до\s+связи|"
    r"прощайте|счастливо\s+оставаться|рахмат.*бол|"
    # Закрывающие фразы ассистента (звонок 27.10.2026, сессия f50d0b4e): «Тогда на этом всё, спасибо
    # за звонок!» — регулярка их не знала, hangup_call модель не вызвала, линия висела 35 с.
    r"спасибо\s+(?:вам\s+)?за\s+(?:звонок|разговор|ваше\s+время|время|уделённое|уделенное|общение)|"
    r"на\s+этом\s+(?:пока\s+)?вс[её]|будем\s+на\s+связи|до\s+скорого|хороших\s+выходных|"
    r"кош\s*бол|сау\s*бол|жакшы\s*кал|жакшы\s*бар|кайра\s*көрүш|күнүңүз\s+жакшы|көрүшкөнчө|"
    r"чалганыңыз\w*\s+(?:үчүн\s+)?рахмат|убакыт\w*\s+(?:бөлгөнүңүз\w*\s+)?(?:үчүн\s+)?рахмат|"
    r"байланышта\s+болобуз|жакшы\s+күн\s+каалайм|"
    r"\bgood\s?bye\b|\bbye\b", re.IGNORECASE)
# «пока» — прощание только в конце короткой реплики («давай, пока»), а не «пока не знаю»
_PAKA_RE = re.compile(r"(?:^|[\s,.!?])пока[\s.!?…]*$", re.IGNORECASE)
# Короткое «да, всё, спасибо» / «рахмат, болду» клиента — он закончил разговор, даже без «до свидания»
# (звонок 27.10.2026). Слабее прощания: если после него агент заговорит не о прощании — отмена.
_THANKS_RE = re.compile(r"спасибо|благодарю|рахмат|чоң\s+рахмат", re.IGNORECASE)
_DONE_RE = re.compile(r"\bвс[её]\b|хорошо|ладно|понятно|договорились|окей|\bок\b|макул|болду|болот|жакшы|бүттү",
                      re.IGNORECASE)


def is_farewell(text: str) -> bool:
    t = " ".join((text or "").split())
    if not t:
        return False
    if _FAREWELL_RE.search(t):
        return True
    return len(t.split()) <= 5 and bool(_PAKA_RE.search(t))


def is_caller_closing(text: str) -> bool:
    """Реплика клиента заканчивает разговор: прощание или короткое «всё, спасибо»."""
    t = " ".join((text or "").split())
    if is_farewell(t):
        return True
    return (0 < len(t.split()) <= 6 and "?" not in t
            and bool(_THANKS_RE.search(t)) and bool(_DONE_RE.search(t)))


def is_assistant_closing(text: str) -> bool:
    """
    Реплика ассистента кончается прощанием. Смотрим только хвост (последние ~2 фразы): «Спасибо
    за звонок в нашу компанию! Чем помочь?» — не прощание; вопрос после прощальной фразы — тоже.
    """
    t = " ".join((text or "").split())
    if not t:
        return False
    tail = t[-90:]
    m = None
    for m in _FAREWELL_RE.finditer(tail):
        pass
    if m is None:
        # «пока» у ассистента прощанием не считаем: реплика приходит кусками, и обрывок «Идея простая: пока»
        # (звонок af6e4d6a, 10.11.2026) читался как прощание — журнал писал «ждём тишины, чтобы завершить звонок»
        return False
    return "?" not in tail[m.end():]

# ---------------------------------------------------------------- одно прощание и сразу трубка
# Этап 5 ТЗ голосов (docs/tz_gemini4_voices.md, 04.12.2026). Жалобы владельца: агент попрощался и долго не клал
# трубку; агент прощался дважды («…жакшы калыңыз» — и ещё раз то же самое). Причина: после hangup_call SIP-адаптер
# ждал НОВОЕ начало речи агента до 8 с, а модель после ответа функции либо прощалась второй раз, либо молчала (8 с
# тишины). Теперь решает код: знает, прощался ли агент в этой реплике, и если да — ответ функции «молчи», трубка
# сразу после доигрывания, звук модели после метки «трубка» в линию не идёт.
FAREWELL_RECENT_SEC = 30.0          # прощание агента «свежее» — не старше этого и после последней речи клиента
MUTUAL_FAREWELL_QUIET_SEC = 0.6     # агент попрощался, клиент ответил прощанием и замолчал — трубка, без 2-го прощания


FAREWELL_GAP_WORDS = 4   # прощальные фразы через 4+ слова друг от друга — два прощания («…жакшы калыңыз. Спасибо, …»)


def farewell_count(text: str) -> int:
    """Сколько прощаний в реплике: подряд идущие прощальные слова («до свидания, всего доброго») — одно."""
    t = " ".join((text or "").split())
    n, last_end = 0, None
    for m in _FAREWELL_RE.finditer(t):
        if last_end is None or len(t[last_end:m.start()].split()) >= FAREWELL_GAP_WORDS:
            n += 1
        last_end = m.end()
    return n


class FarewellTrack:
    """Прощания агента за звонок: сколько раз и когда последнее. Реплика агента копится, пока не сменится говорящий
    (или пока он не замолчит); на каждом фрагменте — вся накопленная реплика. Вызов hangup_call реплику не делит:
    у GPT-Live он приходит, пока прощание ещё дописывается, и одно прощание посчиталось бы дважды."""

    def __init__(self) -> None:
        self._base = 0        # прощаний в прошлых репликах
        self._here = 0        # в текущей реплике
        self.at: Optional[float] = None

    @property
    def count(self) -> int:
        return self._base + self._here

    def on_assistant(self, text: str, closing: bool, now: Optional[float] = None) -> bool:
        """closing — реплика сейчас кончается прощанием. True — посчитано новое прощание."""
        now = now or time.time()
        if closing:
            n = max(self._here, farewell_count(text), 1)
            new = n > self._here
            self._here = n
            self.at = now
            return new
        if len((text or "").split()) >= 4:   # продолжил разговор после прощания — прощания сейчас нет
            self.at = None
        return False

    def new_segment(self) -> None:
        """Реплика агента закончилась (заговорил клиент, агент замолчал)."""
        self._base += self._here
        self._here = 0

    def said(self, last_user_voice_at: float, now: Optional[float] = None) -> bool:
        """Агент уже попрощался после последней речи клиента (и недавно)."""
        now = now or time.time()
        return (self.at is not None and self.at >= last_user_voice_at - 1.0
                and now - self.at <= FAREWELL_RECENT_SEC)


def mutual_farewell_ready(assistant_farewell_at: Optional[float], caller_farewell_at: Optional[float],
                          last_user_voice_at: float, now: Optional[float] = None) -> bool:
    """Агент попрощался, после него клиент ответил прощанием («рахмат, сизге да») и замолчал — кладём трубку сразу:
    иначе модель отвечает на прощание клиента вторым прощанием."""
    now = now or time.time()
    return (assistant_farewell_at is not None and caller_farewell_at is not None
            and caller_farewell_at > assistant_farewell_at
            and last_user_voice_at <= caller_farewell_at + 1.5
            and now - last_user_voice_at >= MUTUAL_FAREWELL_QUIET_SEC)


# Клиент сам хочет закончить: прощание / «всё, спасибо» или явный отказ продолжать разговор.
_END_INTENT_RE = re.compile(
    r"не\s+(?:надо|нужно|интересно|интересует|звоните|звони|беспокойте)|хватит|положи(?:те)?\s+трубку|"
    r"заканчива|отключа(?:юсь|йтесь)|до\s+свидани|"
    r"керек\s+эмес|кызыкпайм|кызыкпайт|кызыгым\s+жок|чалбаңыз|чалбагыла|тынчымды\s+алба",
    re.IGNORECASE)


def caller_wants_to_end(text: str) -> bool:
    """Клиент хочет закончить: решают ПОСЛЕДНИЕ его слова. «До свидания… подождите, а сколько стоит?» — нет."""
    t = " ".join((text or "").split())
    if not t:
        return False
    last = None
    for rx in (_END_INTENT_RE, _FAREWELL_RE):
        for m in rx.finditer(t):
            if last is None or m.end() > last.end():
                last = m
    if last is not None:
        after = t[last.end():]
        return "?" not in after and len(after.split()) < 4
    return is_caller_closing(t)


def hangup_refusal_text(reason: str, last_user_text: str, caller_farewell_at: Optional[float],
                        last_user_voice_at: float, agent_quiet_since: float,
                        now: Optional[float] = None) -> Optional[str]:
    """
    Можно ли модели положить трубку (hangup_call на телефоне). None — можно, строка — отказ для модели.
    Общая для GPT-Live и Gemini Live (call_guard.py).

    Звонок 07.11.2026 (d08c06f4, Gemini): клиент возмущался «ты только говоришь „отправлю“, не объясняешь», агент
    ответил «отправлю в WhatsApp, до свидания» и сам положил трубку — защита пропускала и reason=user_request (модель
    сама решила, что клиент «попросил»), и СОБСТВЕННОЕ прощание агента. Теперь трубку кладут, только если:
    лимит времени / экстренный случай; клиент сам попрощался; клиент просил закончить (user_request подтверждается
    словами клиента); на линии тишина HANGUP_GUARD_SILENCE_SEC после того, как и клиент, и агент замолчали.
    Агент попрощался, а клиент молчит, — звонок положит автозавершение (прощание + тишина), без модели.
    """
    # spam_caller — антиспам (09.11.2026): звонящий не клиент (допрос про устройство системы,
    # троллинг, реклама, оскорбления). Такому агент говорит одну фразу с контактом админа и
    # кладёт трубку, не дожидаясь, пока он попрощается; дальше PostCall зовёт block_spam_contact.
    if reason in ("time_limit_reached", "emergency", "spam_caller"):
        return None
    if caller_farewell_at is not None and last_user_voice_at <= caller_farewell_at + 1.5:
        return None
    if reason == "user_request" and caller_wants_to_end(last_user_text):
        return None
    now = now or time.time()
    if now - max(last_user_voice_at, agent_quiet_since) >= HANGUP_GUARD_SILENCE_SEC:
        return None
    return (
        "Звонок НЕ завершён: клиент не прощался и не просил закончить — он ещё в разговоре. Если клиент что-то "
        "спросил, возразил или недоволен — ответь ему по сути, сам, голосом (не обещай «пришлю» вместо ответа). "
        "Если ты уже попрощался, а клиент молчит, — просто молчи: звонок завершится сам. hangup_call — только "
        "когда клиент сам попрощается или попросит закончить."
    )


# Активные соединения по ассистенту (для статистики /ws/status)
active_live_connections: Dict[str, List[Any]] = {}


def _log(message: str, level: str = "INFO") -> None:
    if level == "ERROR":
        logger.error(f"[LIVE] {message}")
    elif level == "WARNING":
        logger.warning(f"[LIVE] {message}")
    else:
        logger.info(f"[LIVE] {message}")


# ----------------------------------------------------------------------
# Транскрипт: фрагменты → реплики → пары для conversations
# ----------------------------------------------------------------------
class TranscriptCollector:
    """
    GPT-Live отдаёт транскрипт кусками с start_ms/end_ms и без границ реплик;
    пользователь и ассистент могут говорить одновременно. Копим фрагменты по
    ролям, а в конце склеиваем в реплики по порядку времени: новая реплика
    начинается при смене говорящего.
    """

    def __init__(self):
        self.fragments: List[Dict[str, Any]] = []

    def add(self, role: str, text: str, start_ms: Optional[int], end_ms: Optional[int]):
        if not text:
            return
        self.fragments.append({
            "role": role, "text": text,
            "start_ms": start_ms if isinstance(start_ms, (int, float)) else len(self.fragments),
            "end_ms": end_ms,
        })

    def turns(self) -> List[Dict[str, Any]]:
        ordered = sorted(self.fragments, key=lambda f: (f["start_ms"], 0 if f["role"] == "user" else 1))
        turns: List[Dict[str, Any]] = []
        for f in ordered:
            if turns and turns[-1]["role"] == f["role"]:
                # Фрагменты Live режутся посреди слов и сами несут пробелы там,
                # где они нужны («Отвеч» + «аю», «ИИ» + «.») — клеим как есть.
                turns[-1]["text"] += f["text"]
            else:
                turns.append({"role": f["role"], "text": f["text"], "start_ms": f["start_ms"]})
        for t in turns:
            t["text"] = " ".join(t["text"].split())
        return [t for t in turns if t["text"]]

    def pairs(self) -> List[Dict[str, str]]:
        """Пары (user, assistant) для conversations: как у остальных хендлеров."""
        pairs: List[Dict[str, str]] = []
        current_user = ""
        for t in self.turns():
            if t["role"] == "user":
                if current_user:
                    pairs.append({"user": current_user, "assistant": ""})
                current_user = t["text"]
            else:
                if pairs and not pairs[-1]["assistant"] and not current_user:
                    pairs[-1]["assistant"] = t["text"]
                else:
                    pairs.append({"user": current_user, "assistant": t["text"]})
                    current_user = ""
        if current_user:
            pairs.append({"user": current_user, "assistant": ""})
        return pairs


async def _save_dialog(assistant_id: str, session_id: str, pairs: List[Dict[str, str]],
                       duration: Optional[float], record_id: Optional[str], transport: str,
                       conversation_model: Any = Conversation) -> int:
    """
    Записать диалог (в отдельном потоке со своим циклом событий).

    Запись 28 пар подряд — это ~1 секунда на пару синхронной работы с БД. Раньше она шла
    прямо в основном цикле воркера: звонок 21.10.2026 после положенной трубки «висел» ещё
    ~27 секунд, и всё это время замирал звук у ВСЕХ остальных звонков на этом воркере.
    В ConversationService.save_conversation нет ни одного await, поэтому безопасно
    выполнять его в потоке через asyncio.run.
    """
    if not pairs:
        return 0
    return await asyncio.to_thread(
        lambda: asyncio.run(_save_dialog_impl(
            assistant_id, session_id, pairs, duration, record_id, transport, conversation_model)))


async def _save_dialog_impl(assistant_id: str, session_id: str, pairs: List[Dict[str, str]],
                            duration: Optional[float], record_id: Optional[str], transport: str,
                            conversation_model: Any = Conversation) -> int:
    """
    Записать диалог отдельной сессией БД. Первая пара заполняет пустую запись,
    созданную клиентом на старте (к ней привязаны function_logs), остальные —
    новые записи. Возвращает число сохранённых пар.
    """
    from backend.db.session import SessionLocal

    if not pairs:
        return 0
    saved = 0
    db = SessionLocal()
    try:
        rest = pairs
        if record_id:
            try:
                conv = db.get(conversation_model, uuid.UUID(record_id))
            except Exception:
                conv = None
            if conv is not None and not (conv.user_message or conv.assistant_message):
                conv.user_message = pairs[0]["user"] or ""
                conv.assistant_message = pairs[0]["assistant"] or ""
                if hasattr(conv, "audio_duration"):
                    conv.audio_duration = float(duration) if duration is not None else None
                db.commit()
                saved += 1
                rest = pairs[1:]
        for p in rest:
            result = await ConversationService.save_conversation(
                db=db, assistant_id=assistant_id,
                user_message=p["user"] or "", assistant_message=p["assistant"] or "",
                session_id=session_id, caller_number=None,
                client_info={"transport": transport},
                audio_duration=float(duration) if duration is not None else None,
                tokens_used=0,
            )
            if result is not None:
                saved += 1
    except Exception as exc:
        _log(f"save dialog failed: {exc}\n{traceback.format_exc()}", "ERROR")
    finally:
        db.close()
    return saved


# ----------------------------------------------------------------------
# Сессия
# ----------------------------------------------------------------------
def live_media_options(assistant: Any) -> Dict[str, Any]:
    """
    Кодек и триггеры для OpenAILiveClient. G.711 μ-law 8 кГц — только если SIP-роут выбрал
    адаптеру профиль без ресемплинга (assistant.live_phone_g711, не колонка): обе стороны
    должны договориться о частоте, иначе звук пойдёт не той скоростью.
    """
    return {
        "audio_codec": "pcmu" if getattr(assistant, "live_phone_g711", False) else "pcm",
        "decision_triggers": [CALL_DECISION_TRIGGER] if DECISION_TRIGGERS else None,
    }


class LiveVoiceSession:
    """Один диалог: сокет клиента + сессия GPT-Live."""

    def __init__(self, websocket: WebSocket, assistant: Any, client: OpenAILiveClient,
                 db: Optional[Session], client_id: str, telephony: bool = False,
                 assistant_type: str = "openai", call_log: Optional[CallLogRecorder] = None,
                 default_greeting: str = DEFAULT_GREETING) -> None:
        self.ws = websocket
        self.assistant = assistant
        self.client = client
        self.db = db
        self.client_id = client_id
        self.telephony = telephony
        register = getattr(websocket, "set_wrap_up", None)   # SIP-адаптер: предел длительности звонка
        if callable(register):
            register(self.wrap_up_for_time_limit)

        self.transcript = TranscriptCollector()
        self.started_at = time.time()
        self.stop_event = asyncio.Event()
        self.closed = False
        self.assistant_speaking = False
        self._last_audio_at = 0.0
        self._first_audio_at: Optional[float] = None
        self.audio_bytes_out = 0
        self.audio_deltas_out = 0
        self.audio_chunks_in = 0
        # Буфер стенограммы для лога: фрагменты склеиваются в реплику и пишутся при смене говорящего
        self._log_buf: Dict[str, str] = {"user": "", "assistant": ""}
        self._log_role: Optional[str] = None
        self.function_calls = 0
        self.delegations = 0
        self._backend_at = 0.0          # последнее движение бэкенда: делегирование, функция, ответ бэкенда
        self._dead_air_nudges = 0
        self._dead_air_anchor = 0.0
        # Делегирования, в которых бэкенд вызвал хоть одну функцию; остальные — поход за ответом из промпта
        self._tool_delegations: set = set()
        self.errors = 0
        self.decision_errors = 0   # сбои Native Decisions (decision_failed): разговор не задевают
        self.backend_text = ""
        self._tasks: list = []
        self.assistant_type = assistant_type
        self.default_greeting = default_greeting
        # Журнал звонка (страница «Диалоги»): у карточек ElevenLabs на GPT-Live. Виджет сохраняет
        # журнал сам в конце сессии, у телефонного звонка его сохраняет SIP-роут.
        self.call_log = call_log
        self._owns_call_log = bool(call_log) and call_log.channel != "phone"
        self.on_session_end = None  # конец разговора (кошелёк), до сохранения журнала
        self._user_spoke_at: Optional[float] = None
        # Конец речи клиента по звуку (см. INPUT_VOICED_RMS): последний громкий кусок входа, уровень шума линии
        # и когда ассистент в прошлый раз начал отвечать (звук до этого момента к новому ответу не относится)
        self._last_user_audio_at: float = 0.0
        self._input_floor: Optional[float] = None
        self._reply_started_at: float = 0.0
        # Подавление эха/шума линии, пока агент говорит (echo_gate.py; только телефон)
        self.echo_gate = LineEchoGate(enabled=ECHO_GATE_ENABLED)
        # Длинные ответы (монологи): длительность каждого ответа, когда он закончился
        self.reply_durations: List[float] = []
        # Автозавершение звонка: последняя речь клиента (не обнуляется), прощание — когда и чьё,
        # отправлена ли команда «положить трубку»
        self._last_user_voice_at: float = 0.0
        self._farewell_at: Optional[float] = None
        self._caller_farewell_at: Optional[float] = None   # прощание именно клиента (для hangup_call)
        self.farewells = FarewellTrack()   # прощания агента: сколько раз и когда последнее (одно прощание → трубка)
        self._mutual_hangup = False
        self._hangup_sent = False
        # Пейсинг входящего аудио (token bucket): GPT-Live принимает не быстрее 1.2x
        # реального темпа всплесками до ~5 с. Мост копит аудио в очередь при задержке
        # хендлера (подключение, стопор event loop) и выгружает пачкой — без ограничения
        # OpenAI роняет её (input_audio_rate_limit_exceeded). Разрешение копится по 1.2x
        # реального времени, но не больше AUDIO_BURST_CAP секунд, и тратится на каждый
        # кусок; обгон — кусок пропускаем. Предыдущая (накопительная) схема копила кредит
        # без потолка, и на длинном звонке всплеск снова пробивал лимит.
        self._audio_allowance: float = AUDIO_BURST_CAP
        self._audio_last_ts: Optional[float] = None
        # Native Decisions: текущее настроение клиента, когда давали подсказку, какие намерения уже
        # отработали (каждое — один раз за звонок), направление звонка (автоответчик — только исходящие)
        self.decisions = 0
        self.repeats: Dict[str, int] = {}
        self.hangup_rejections = 0
        # Данные для автоматической диагностики звонка (_log_diagnostics)
        self.function_times: List[tuple] = []     # (имя функции, секунды)
        self.voiced_bytes = 0                     # сколько реально прозвучало речи ассистента
        self.close_seconds: Optional[float] = None  # сколько заняло закрытие сессии GPT-Live
        self._mood = "neutral"
        self._mood_hint_at = 0.0
        self._mood_seen = ("neutral", 0)  # последнее настроение от Decisions и сколько раз подряд
        self._intents_done: set = set()
        self._cue_hint_at: Dict[str, float] = {}
        self.emotion_hints = 0
        self.direction = getattr(assistant, "sip_direction", None)
        # Язык разговора держит код (live_language.py): явная просьба / две кыргызские реплики → постоянная инструкция
        self.lang_lock = LanguageLock()
        self._last_user_text = ""
        self._user_turns: List[str] = []  # законченные реплики клиента — что он уже рассказал (смена языка)
        # Метрики языка и шаблонности для журнала звонка
        self._assistant_turns: List[str] = []
        self._dialog: List[tuple] = []  # (role, text) по порядку — недавний разговор для закрепления языка
        self.lang_mismatch = 0                 # ответы агента не на закреплённом языке
        self.lang_switch_lag: Optional[int] = None  # сколько ответов агента прошло, пока он перешёл на язык
        self._since_lock = 0
        # Перебивание держит код (barge_in.py, только телефон): клиент заговорил поверх агента — звук агента в
        # линию не идёт, пока модель не уступит; модель получает инструкцию слушать
        self.barge = BargeInDetector(enabled=HARD_BARGE_IN)
        self._barge_pending = ""            # причина: перебивание найдено в синхронной части, действие — async
        self._barge_drop = False
        self._barge_drop_at = 0.0
        self._barge_voice_at = 0.0          # последний голос модели во время глушения
        self._barge_model_paused = False    # модель хоть раз замолчала после перебивания
        self._dropped_text = ""             # что модель говорила, а клиент уже не услышал
        self.barge_total = 0
        self.barge_by = {"voice": 0, "words": 0, "decisions": 0}
        self._stop_scan_from = 0            # с какого места реплики клиента искать новую просьбу замолчать
        self._brevity_locked = ""           # почему агент переведён на короткие ответы (пусто — не переведён)

    # ------------------------------------------------------------------ helpers
    async def emit(self, data: Dict[str, Any]) -> None:
        if self.closed:
            return
        try:
            await self.ws.send_json(data)
        except Exception as exc:
            _log(f"send to client failed ({data.get('type')}): {exc}", "WARNING")

    def _track(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.append(task)
        task.add_done_callback(lambda t: self._tasks.remove(t) if t in self._tasks else None)

    # ------------------------------------------------------------------ greeting
    async def greet(self) -> None:
        greeting = (getattr(self.assistant, "greeting_message", None) or self.default_greeting).strip()
        if not greeting:
            return
        if self.client.greeting_in_start:
            _log(f"greeting sent in session.start: {greeting[:60]}")
            if self.call_log:
                self.call_log.add("session", "Приветствие передано в session.start (без отдельного запроса)")
            self._track(self._greeting_fallback(greeting))
            return
        if await self.client.say_greeting(greeting):
            _log(f"greeting requested: {greeting[:60]}")

    async def _greeting_fallback(self, greeting: str) -> None:
        try:
            await asyncio.sleep(GREETING_FALLBACK_SEC)
        except asyncio.CancelledError:
            return
        if self._first_audio_at is not None or self._user_spoke_at is not None or self.stop_event.is_set():
            return
        _log(f"no audio {GREETING_FALLBACK_SEC:.0f}s after start, re-requesting greeting via instructions.append",
             "WARNING")
        if self.call_log:
            self.call_log.add("session", "Модель молчит после старта — приветствие запрошено повторно")
        await self.client.say_greeting(greeting)

    # ------------------------------------------------------------------ speech state
    async def _on_audio_delta(self, delta_b64: str) -> None:
        if not delta_b64:
            return
        self.audio_bytes_out += len(delta_b64) * 3 // 4
        self.audio_deltas_out += 1
        if self._first_audio_at is None:
            self._first_audio_at = time.time()
            _log(f"first audio from model {self._first_audio_at - self.started_at:.2f}s after session start")
        if self._barge_drop and not self._barge_release(delta_b64):
            return  # клиент перебил: этот звук модели в линию не идёт
        if not self._is_voiced(delta_b64):
            await self.emit({"type": "response.audio.delta", "delta": delta_b64})
            return
        self._last_audio_at = time.time()
        self.voiced_bytes += len(delta_b64) * 3 // 4
        if not self.assistant_speaking:
            self.assistant_speaking = True
            self.barge.rearm()  # новый ответ — снова можно перебить
            now = time.time()
            if self.call_log:
                if self._user_spoke_at is not None:
                    # Транскрипт — запасной замер (фрагменты идут с запаздыванием), главный — по звуку линии
                    ms = int((now - self._user_spoke_at) * 1000)
                    sound_ms = self._sound_gap_ms(now)
                    if sound_ms is not None:
                        self.call_log.latencies_ms.append(sound_ms)
                        self.call_log.add("tts", f"Ассистент начал говорить через {sound_ms} мс после конца речи "
                                                 f"клиента (по звуку линии; по транскрипту {ms} мс)")
                    else:
                        self.call_log.latencies_ms.append(ms)
                        self.call_log.add("tts", f"Ассистент начал говорить через {ms} мс после речи клиента")
                    self._user_spoke_at = None
                else:
                    self.call_log.add("tts", "Ассистент начал говорить")
            self._reply_started_at = now
            await self.emit({"type": "assistant.speech.started", "response_id": self.client.session_id,
                             "timestamp": time.time()})
        await self.emit({"type": "response.audio.delta", "delta": delta_b64})

    def _sound_gap_ms(self, now: float) -> Optional[int]:
        """Пауза от последнего громкого звука клиента до ответа, мс; None — звук не подходит для замера."""
        last = self._last_user_audio_at
        if not last or last <= self._reply_started_at or now - last > 15.0:
            return None
        return int((now - last) * 1000)

    def _gate_input(self, audio_b64: str, dur: float) -> str:
        """
        Телефон: (1) клиент заговорил поверх звучащего агента дольше поддакивания → _barge_pending (barge_in.py);
        (2) пока агент говорит (и ECHO_TAIL_SEC после), тихий звук линии приглушается (echo_gate.py).
        """
        if not self._is_phone() or not (self.echo_gate.enabled or self.barge.enabled):
            return audio_b64
        try:
            pcm = base64.b64decode(audio_b64)
        except Exception:
            return audio_b64
        now = time.time()
        if self.barge.enabled and audioop is not None and not self._barge_drop and not self._hangup_sent:
            try:
                rms = audioop.rms(pcm, 2)
            except Exception:
                rms = 0
            audible = (bool(self._last_audio_at) and now - self._last_audio_at < BARGE_AUDIBLE_SEC
                       and self._last_audio_at - self._reply_started_at >= BACKCHANNEL_SEC - 0.01)
            if self.barge.feed(rms, dur, audible, self.echo_gate.threshold(), self.echo_gate.speech_rms):
                self._barge_pending = "voice"
        agent_active = bool(self.assistant_speaking or (self._last_audio_at and now - self._last_audio_at < ECHO_TAIL_SEC))
        if not self.echo_gate.enabled:
            if not agent_active:
                self.echo_gate.observe(pcm)  # уровень речи клиента нужен остановке агента и без ворот
            return audio_b64
        out = self.echo_gate.process(pcm, agent_active, dur, now)
        return audio_b64 if out is pcm else base64.b64encode(out).decode()

    # ------------------------------------------------------------------ перебивание (barge_in.py)
    def _agent_audible(self, now: float) -> bool:
        return bool(self.assistant_speaking or (self._last_audio_at and now - self._last_audio_at < BARGE_AUDIBLE_SEC))

    async def _hard_barge_in(self, source: str, now: Optional[float] = None) -> None:
        """
        Клиент перебил: звук агента в линию больше не идёт, мост сбрасывает очередь, модель получает инструкцию
        замолчать и ответить на слова клиента. Звук вернётся, когда модель уступит (_barge_release).
        """
        now = now or time.time()
        if self._barge_drop or self._hangup_sent or not self._is_phone():
            return
        self._barge_drop = True
        self._barge_drop_at = now
        self._barge_voice_at = now
        self._barge_model_paused = False
        self._dropped_text = ""
        self.barge_total += 1
        self.barge_by[source] = self.barge_by.get(source, 0) + 1
        if source == "voice":
            self.barge.expect_words(now)  # слов клиента не будет — значит, это было эхо или шум
        heard = " ".join(self._log_buf.get("assistant", "").split())
        why = {"voice": "заговорил поверх агента", "words": "попросил замолчать или подождать",
               "decisions": "попросил замолчать (Decisions)"}.get(source, source)
        _log(f"barge-in #{self.barge_total} ({source}): agent audio cut after «{heard[-80:]}»")
        if self.call_log:
            self.call_log.interruptions += 1
            self.call_log.add("session", f"Клиент {why} — звук агента остановлен кодом, модели велено слушать")
        # Ответ, который клиент перебил, закончился сейчас: длительность, строка журнала, конец речи для виджета
        if self.assistant_speaking:
            self.assistant_speaking = False
            if self._reply_started_at:
                self.reply_durations.append(max(0.0, now - self._reply_started_at))
            self._flush_log("assistant")
            await self.emit({"type": "assistant.speech.ended", "timestamp": now})
        # Очередь моста сброшена — эха почти не будет: эхо-ворота перестают глушить клиента через ~0,25 с
        self._last_audio_at = min(self._last_audio_at, now - ECHO_TAIL_SEC + 0.25)
        await self.emit({"type": "conversation.interrupted", "reason": "caller_barge_in"})
        try:
            if self.barge_total <= BARGE_INSTRUCTIONS_MAX:
                await self.client.append_instructions(BARGE_HINT)
            else:
                await self.client.append_thinking(BARGE_HINT)
        except Exception as exc:
            _log(f"barge-in hint failed: {exc}", "WARNING")
        if self.barge_total >= 2:
            await self._lock_brevity("клиент перебивал агента")

    def _barge_release(self, delta_b64: str) -> bool:
        """
        Во время глушения: True — звук модели снова можно пускать в линию (этот кусок уже пойдёт).
        Пускаем, когда модель после перебивания хоть раз замолчала (старый ответ брошен) и клиент молчит; или
        когда глушим дольше BARGE_DROP_MAX_SEC и модель сделала паузу.
        """
        now = time.time()
        voiced = self._is_voiced(delta_b64)
        if now - self._barge_voice_at >= BARGE_RELEASE_MODEL_QUIET:
            self._barge_model_paused = True
        caller_quiet = now - max(self._last_user_audio_at, self._barge_drop_at) >= BARGE_RELEASE_CALLER_QUIET
        timed_out = now - self._barge_drop_at >= BARGE_DROP_MAX_SEC
        if self._barge_model_paused and (caller_quiet or timed_out):
            self._barge_drop = False
            dropped = " ".join(self._dropped_text.split())
            self._dropped_text = ""
            if dropped and self.call_log:
                self.call_log.add("session", f"Не прозвучало (клиент перебил): «{dropped[:160]}»")
            return True
        if voiced:
            self._barge_voice_at = now
        return False

    async def _lock_brevity(self, why: str) -> None:
        """Постоянная инструкция «отвечай коротко» до конца звонка (один раз)."""
        if self._brevity_locked or self.stop_event.is_set():
            return
        self._brevity_locked = why
        _log(f"brevity lock: {why}")
        if self.call_log:
            self.call_log.add("session", f"Агент переведён на короткие ответы до конца звонка: {why}")
        try:
            await self.client.append_instructions(BREVITY_HINT)
        except Exception as exc:
            _log(f"brevity lock failed: {exc}", "WARNING")

    async def wrap_up_for_time_limit(self) -> None:
        """Предел длительности звонка из настроек агента (services/call_limits.py): итог, «администратор
        продолжит», прощание, hangup_call(time_limit_reached)."""
        if self.stop_event.is_set():
            return
        from backend.services.call_limits import TIME_LIMIT_HINT
        _log("call time limit: asking the model to wrap up the call")
        try:
            await self.client.append_instructions(TIME_LIMIT_HINT + _HINT_LANG)
        except Exception as exc:
            _log(f"time-limit wrap-up hint failed: {exc}", "WARNING")

    async def wrap_up_for_wallet(self) -> None:
        """Кошелёк почти пуст (WalletMeter.on_low): модель вежливо заканчивает разговор, а не обрывается."""
        if self.stop_event.is_set():
            return
        _log("wallet low: asking the model to wrap up the call")
        try:
            await self.client.append_instructions(WALLET_WRAP_UP_HINT)
        except Exception as exc:
            _log(f"wallet wrap-up hint failed: {exc}", "WARNING")

    async def _on_stop_request(self, source: str, now: float, lock: bool = True) -> None:
        """Клиент просит замолчать / подождать / дать сказать (словами или по Decisions) — это не прощание."""
        if self._agent_audible(now) or self._barge_drop:
            await self._hard_barge_in(source, now)
            if lock:
                await self._lock_brevity("клиент попросил замолчать")

    def _track_input_level(self, audio_b64: str) -> None:
        """Вход клиента, пока ассистент молчит: громкий кусок над шумом линии = клиент ещё говорит."""
        if audioop is None or self.assistant_speaking:
            return
        try:
            rms = audioop.rms(base64.b64decode(audio_b64), 2)
        except Exception:
            return
        floor = self._input_floor
        is_speech = rms >= max(INPUT_VOICED_RMS, (floor or 0.0) * INPUT_FLOOR_FACTOR)
        self._input_floor = update_floor(floor, rms, is_speech)   # речь не поднимает «пол» (echo_gate.py)
        if is_speech:
            self._last_user_audio_at = time.time()

    @staticmethod
    def _is_voiced(delta_b64: str) -> bool:
        if audioop is None:
            return True  # без audioop — как раньше: любой звук = речь
        try:
            return audioop.rms(base64.b64decode(delta_b64), 2) >= VOICED_RMS
        except Exception:
            return True

    # ------------------------------------------------------------------ прощание → завершение звонка
    def _is_phone(self) -> bool:
        return bool(self.telephony or (self.call_log is not None and self.call_log.channel == "phone"))

    def _scan_farewell(self, role: str, text: str) -> None:
        """
        Вызывается на каждом фрагменте стенограммы с накопленной репликой роли.

        Клиент: прощание или короткое «всё, спасибо» → ждём тишины. Ассистент: решает его ПОСЛЕДНЯЯ
        реплика — кончается прощанием → ждём тишины; заговорил о другом (вопрос, новое предложение) —
        разговор продолжается, прощание снимаем. Прощание ассистента до первой речи клиента (это
        приветствие «спасибо за звонок в …») не считаем.
        """
        if not self._is_phone():
            return
        if role == "assistant":
            # прощания агента считаем и после hangup_call: второе прощание — то, что ловим (этап 5)
            closing = self._last_user_voice_at > 0 and is_assistant_closing(text)
            if self.farewells.on_assistant(text, closing) and self.farewells.count >= 2 and self.call_log:
                self.call_log.add("session", f"Агент попрощался ещё раз (прощание №{self.farewells.count})",
                                  level="warning")
        if self._hangup_sent:
            return
        if role == "user":
            closing = is_caller_closing(text)
        else:
            if not closing:
                if self._farewell_at is not None and len(text.split()) >= 4:
                    self._farewell_at = None
                    if self.call_log:
                        self.call_log.add("session", "Прощание отменено: ассистент продолжил разговор")
                return
        if closing:
            if self._farewell_at is None and self.call_log:
                self.call_log.add("session",
                                  f"Прощание ({'клиент' if role == 'user' else 'ассистент'}): "
                                  f"ждём тишины, чтобы завершить звонок")
            self._farewell_at = time.time()
            if role == "user":
                self._caller_farewell_at = self._farewell_at

    def _should_auto_hangup(self, now: float) -> bool:
        """
        Прощание было, после него КЛИЕНТ молчит достаточно долго.

        Тишину считаем только по клиенту (_last_user_voice_at): поток аудио от
        GPT-Live непрерывный (в паузах — тишина-аудио), поэтому «ассистент молчит»
        по приходу аудио определить нельзя — именно на этом автосброс не срабатывал
        17.10.2026. Порог тишины берём с запасом, чтобы ассистент успел договорить
        своё прощание (оно играет в реальном темпе ~3 с).
        """
        if not AUTO_HANGUP or self._hangup_sent or self._farewell_at is None or not self._is_phone():
            return False
        # агент уже попрощался, клиент ответил прощанием и замолчал — трубка сразу, без второго прощания агента
        if mutual_farewell_ready(self.farewells.at, self._caller_farewell_at, self._last_user_voice_at, now):
            self._mutual_hangup = True
            return True
        # клиент заговорил после прощания — разговор продолжается, отменяем прощание
        if self._last_user_voice_at > self._farewell_at + 1.5:
            self._farewell_at = None
            return False
        # клиент сейчас говорит (только что был фрагмент речи) — ждём
        if now - self._last_user_voice_at < 1.0:
            return False
        # ассистент ещё договаривает — ждём, трубку кладём только в общей тишине
        if now - self._last_audio_at < HANGUP_ASSISTANT_QUIET_SEC:
            return False
        quiet_since = max(self._last_user_voice_at, self._farewell_at)
        return now - quiet_since >= HANGUP_SILENCE_SEC

    async def _auto_hangup(self) -> None:
        self._hangup_sent = True
        _log("auto hangup after farewell" + (" (mutual)" if self._mutual_hangup else ""))
        if self.call_log:
            self.call_log.add("session", "Автозавершение звонка: агент попрощался, клиент ответил прощанием — кладём "
                                         "трубку, не дожидаясь второго прощания агента" if self._mutual_hangup else
                              "Автозавершение звонка: прощание и тишина (модель hangup_call не вызвала)")
        # взаимное прощание: агент может ещё доигрывать свою фразу — адаптер дождётся, пока очередь звука проиграна
        await self.emit({"type": "call.hangup", "reason": "farewell", "drain": self._mutual_hangup})

    async def _speech_watch(self) -> None:
        """Ассистент «договорил», если аудио не приходило OUTPUT_IDLE_SEC."""
        try:
            while not self.stop_event.is_set():
                await asyncio.sleep(0.1)
                if self.assistant_speaking and time.time() - self._last_audio_at > OUTPUT_IDLE_SEC:
                    self.assistant_speaking = False
                    if self._reply_started_at:
                        took = max(0.0, self._last_audio_at - self._reply_started_at)
                        self.reply_durations.append(took)
                        if took >= BREVITY_REPLY_SEC and self._is_phone():
                            self._track(self._lock_brevity(f"ответ длился {int(took)} с — это монолог"))
                    self._flush_log("assistant")
                    await self.emit({"type": "assistant.speech.ended", "timestamp": time.time()})
                if self.barge.check_false(time.time()) and self.call_log:
                    self.call_log.add("session", "Остановка агента сработала без слов клиента — похоже, это было эхо "
                                      "или шум линии")
                    if self.barge.disabled_reason:
                        self.call_log.add("session", "Остановку агента по голосу клиента код выключил до конца "
                                          f"звонка: {self.barge.disabled_reason}", level="warning")
                if self._should_auto_hangup(time.time()):
                    await self._auto_hangup()
                elif self._dead_air_due(time.time()):
                    await self._nudge_dead_air(time.time())
        except asyncio.CancelledError:
            pass

    def _dead_air_due(self, now: float) -> bool:
        """Агент говорил последним и без вопроса, после этого DEAD_AIR_SEC тишины: клиент молчит, бэкенд не работает."""
        if (not DEAD_AIR_NUDGE or not self._is_phone() or self._hangup_sent or self._farewell_at is not None
                or self.assistant_speaking or self._dead_air_nudges >= DEAD_AIR_MAX):
            return False
        if self._first_audio_at is None or self._last_user_voice_at <= 0 or not self._assistant_turns:
            return False
        if self._last_audio_at <= self._last_user_voice_at:
            return False  # последним говорил клиент — модель отвечает сама
        last = max(self._last_user_voice_at, self._last_audio_at, self._backend_at)
        if now - last < DEAD_AIR_SEC or last <= self._dead_air_anchor:
            return False
        return not self._assistant_turns[-1].rstrip().endswith("?")

    async def _nudge_dead_air(self, now: float) -> None:
        self._dead_air_nudges += 1
        self._dead_air_anchor = max(self._last_user_voice_at, self._last_audio_at, self._backend_at)
        silent = now - self._dead_air_anchor
        _log(f"dead air {silent:.1f}s after assistant «{self._assistant_turns[-1][-60:]}» — nudge #{self._dead_air_nudges}",
             "WARNING")
        if self.call_log:
            self.call_log.add("session", f"Тишина {silent:.0f} с после слов агента «{self._assistant_turns[-1][-80:]}» — "
                                         f"подсказка модели сделать обещанное или продолжить разговор", level="warning")
        try:
            await self.client.append_instructions(DEAD_AIR_HINT)
        except Exception as exc:
            _log(f"dead air nudge failed: {exc}", "WARNING")

    def _log_transcript(self, role: str, delta: str) -> None:
        """Копим фрагменты по ролям, пишем реплику в лог при смене говорящего."""
        if self._log_role and self._log_role != role:
            self._flush_log(self._log_role)
        self._log_role = role
        self._log_buf[role] += delta
        if role == "user" and delta.strip():
            lang = self.lang_lock.feed_partial(self._log_buf[role], time.time())
            if lang:
                self._track(self._lock_language(lang))
        if AUTO_HANGUP and delta.strip():
            self._scan_farewell(role, self._log_buf[role])

    async def _lock_language(self, lang: str) -> None:
        """Постоянная инструкция голосовой модели на выбранном языке (до конца сессии или до новой просьбы)."""
        self.lang_switch_lag = None
        self._since_lock = 0
        why = {"request": "клиент попросил", "speech_ru": "клиент перешёл на русский"}.get(
            self.lang_lock.reason, "клиент говорит по-кыргызски")
        _log(f"language lock: {lang} ({self.lang_lock.reason})")
        if self.call_log:
            self.call_log.add("session", f"{LOCK_LOG[lang]} ({why})")
        try:
            await self.client.append_instructions(lock_instruction(lang, self._dialog))
        except Exception as exc:
            _log(f"language lock failed: {exc}", "WARNING")

    def _flush_log(self, role: str) -> None:
        if role == "assistant":
            self.farewells.new_segment()
        text = " ".join(self._log_buf.get(role, "").split())
        if role == "user":
            self._stop_scan_from = 0
        if role == "user" and text:
            self._last_user_text = text
            self._user_turns = (self._user_turns + [text])[-8:]
            lang = self.lang_lock.feed_turn(text, time.time())
            if lang:
                self._track(self._lock_language(lang))
        if text:
            self._dialog = (self._dialog + [(role, text)])[-16:]
            _log(f"{role}: {text[:300]}")
            if self.call_log:
                if role == "user":
                    self.call_log.user_turns += 1
                    self.call_log.add("user", f"Клиент: «{text}»")
                else:
                    self.call_log.assistant_turns += 1
                    self.call_log.add("assistant", f"Ассистент: «{text}»")
        if role == "assistant" and text:
            self._assistant_turns.append(text)
            lang = self.lang_lock.locked
            if lang:
                ok = reply_in_language(lang, text)
                if self.lang_switch_lag is None:
                    if ok:
                        self.lang_switch_lag = self._since_lock
                    self._since_lock += 1
                if not ok:
                    self.lang_mismatch += 1
            for name, rx in REPEAT_WORDS.items():
                found = len(rx.findall(text))
                if found:
                    self.repeats[name] = self.repeats.get(name, 0) + found
        self._log_buf[role] = ""

    def _log_diagnostics(self, elapsed: float) -> None:
        """
        Автоматический «обход» звонка: итоговая диагностика одной пачкой строк в журнале.
        Владельцу не нужно читать весь журнал, чтобы понять, был ли звонок здоровым:
        задержки ответов, монологи, медленные функции, ошибки, повторы слов, закрытие сессии.
        """
        if not self.call_log:
            return
        issues: List[str] = []
        info: List[str] = []

        lat = self.call_log.latencies_ms
        if lat:
            slow = [x for x in lat if x > SLOW_REPLY_MS]
            info.append(f"ответов с замером задержки {len(lat)}: средняя {int(sum(lat) / len(lat))} мс, "
                        f"максимум {max(lat)} мс")
            if slow:
                issues.append(f"{len(slow)} из {len(lat)} ответов медленнее 2,5 с (максимум {max(lat)} мс)")
        else:
            info.append("задержку ответов измерить не удалось (клиент не говорил или транскрипт не пришёл)")

        long_replies = [d for d in self.reply_durations if d >= LONG_REPLY_SEC]
        if long_replies:
            issues.append(f"{len(long_replies)} ответ(ов) длиннее {int(LONG_REPLY_SEC)} с (самый длинный "
                          f"{int(max(long_replies))} с) — монолог, клиент перестаёт слушать")
        if self.echo_gate.summary():
            info.append(self.echo_gate.summary())
        # 27.11.2026 (звонок f9b4a269): перебивания GPT-Live раньше не считались вовсе («перебиваний: 0»)
        if self.barge_total:
            how = ", ".join(f"{n} — {w}" for w, n in (
                ("голосом поверх агента", self.barge_by.get("voice", 0)),
                ("словами «стоп / подождите / токто»", self.barge_by.get("words", 0)),
                ("по Decisions", self.barge_by.get("decisions", 0))) if n)
            info.append(f"клиент перебивал агента {self.barge_total} раз ({how}) — звук агента останавливал код")
            if self.barge_total >= 3:
                issues.append(f"клиент перебивал агента {self.barge_total} раз — агент говорил слишком долго или не "
                              f"слушал; проверьте, не длинная ли инструкция и знает ли агент ответы наизусть")
        if self.barge.false_count:
            info.append(f"остановок без слов клиента (эхо/шум): {self.barge.false_count}")
        if self._brevity_locked:
            info.append(f"короткие ответы включены по ходу звонка: {self._brevity_locked}")

        if elapsed > 20 and self.voiced_bytes:
            talk = self.voiced_bytes / (self.client.io_rate * 2)
            share = talk / elapsed
            info.append(f"агент говорил {int(talk)} с из {int(elapsed)} с ({int(share * 100)}%)")
            if share > 0.6:
                issues.append(f"агент говорил {int(share * 100)}% времени — это монолог, а не диалог (норма до 55%)")

        if self.function_times:
            name, secs = max(self.function_times, key=lambda x: x[1])
            info.append(f"функций {len(self.function_times)}, самая долгая — {name} {secs:.1f} с")
            if secs >= 3.0:
                issues.append(f"функция {name} выполнялась {secs:.1f} с — клиент слышал паузу")
            same = {}
            for n, _ in self.function_times:
                same[n] = same.get(n, 0) + 1
            for n, c in same.items():
                if c >= 3:
                    issues.append(f"функция {n} вызвана {c} раза — проверьте, что ответ не лежит в промпте")

        # Звонок af6e4d6a (10.11.2026): 4 похода к бэкенду, два без функций (цена, «это программа?») — ответ лежал
        # в промпте, клиент слышал «одну секунду» и паузу. Такие походы видно только по разнице счётчиков.
        plain = self.delegations - len(self._tool_delegations)
        if plain >= 2:
            issues.append(f"голосовая модель {plain} раз уходила к бэкенду без функции — ответ, скорее всего, был "
                          f"в промпте (цены, факты); клиент слышал паузу. Проверьте раздел знаний «наизусть»")
        stall = self.repeats.get("одну секунду/минутку", 0) + self.repeats.get("сейчас уточню/посмотрю", 0)
        if stall:
            issues.append(f"агент тянул время («одну секунду», «сейчас уточню») {stall} раз — для клиента это «не знаю»")

        # 22.11.2026 (2211-live-kyrgyz): язык и шаблонность — цифрами
        if self.lang_lock.locked:
            word = {"ky": "кыргызский", "ru": "русский"}[self.lang_lock.locked]
            if self.lang_switch_lag is None:
                issues.append(f"язык закреплён ({word}), но агент так и не ответил на нём")
            elif self.lang_switch_lag > 0:
                issues.append(f"на {word} агент перешёл не сразу: через {self.lang_switch_lag} ответ(а) после просьбы")
            if self.lang_mismatch:
                issues.append(f"ответов не на языке клиента ({word}): {self.lang_mismatch}")
            else:
                info.append(f"язык: {word}, все ответы на нём")
        try:
            past = repeated_from_past_calls(getattr(self.assistant, "id", None), self._assistant_turns[1:])
        except Exception:
            past = []
        if len(past) >= 2:
            issues.append(f"агент повторил {len(past)} фраз(ы) из прошлых звонков дословно (шаблонная речь), "
                          f"например «{past[0][:80]}» — уберите готовые фразы из инструкции")
        elif past:
            info.append(f"фраза из прошлых звонков: «{past[0][:80]}»")

        if self.repeats and any(v >= REPEAT_WARN_AT for v in self.repeats.values()):
            top = max(self.repeats.items(), key=lambda x: x[1])
            issues.append(f"слово-паразит «{top[0]}» повторено {top[1]} раз")

        if self._is_phone() and self.farewells.count:
            if self.farewells.count >= 2:
                issues.append(f"агент прощался {self.farewells.count} раза — должно быть одно прощание")
            else:
                info.append("прощаний агента: 1")

        if self.errors:
            issues.append(f"ошибок GPT-Live: {self.errors}")
        if self.decision_errors:
            info.append(f"сбоев подсказок Decisions {self.decision_errors} (на разговор не влияют)")
        if self.call_log.function_errors:
            issues.append(f"функций с ошибкой: {self.call_log.function_errors}")
        if self.close_seconds is not None and self.close_seconds > 3.0:
            issues.append(f"закрытие сессии заняло {self.close_seconds:.1f} с (итоговый usage не пришёл)")

        if issues:
            for text in issues:
                self.call_log.add("diag", f"Диагностика: {text}", level="warning")
        else:
            self.call_log.add("diag", "Диагностика: замечаний нет")
        self.call_log.add("diag", "Итого по звонку: " + "; ".join(info))

    def _log_repeat_summary(self) -> None:
        """Одна строка в журнал звонка: какие слова ассистент повторял и сколько раз."""
        if not self.call_log or not self.repeats:
            return
        parts = ", ".join(f"«{k}» {v}" for k, v in sorted(self.repeats.items(), key=lambda x: -x[1]))
        noisy = any(v >= REPEAT_WARN_AT for v in self.repeats.values())
        self.call_log.add("session", f"Повторяющиеся слова ассистента: {parts}",
                          level="warning" if noisy else "info")

    # ------------------------------------------------------------------ Live events
    async def handle_live_events(self) -> None:
        try:
            # Читаем до конца потока, даже когда звонок уже остановлен: session.closed (итоговый
            # usage) приходит ПОСЛЕ session.close, и если здесь выйти раньше, client.close() ждёт его
            # весь таймаут впустую — на звонке 21.10.2026 это были лишние 15 секунд на каждом звонке
            async for event in self.client.receive_events():
                await self._on_live_event(event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log(f"live event loop error: {exc}\n{traceback.format_exc()}", "ERROR")
        finally:
            self.stop_event.set()

    async def _on_live_event(self, event: Dict[str, Any]) -> None:
        etype = event.get("type", "")

        # Звонок уже остановлен, ждём только закрытия сессии: звук и транскрипт клиенту не нужны
        if self.stop_event.is_set() and etype not in ("session.closed", "session.usage.updated", "error"):
            return

        if etype == "session.output_audio.delta":
            await self._on_audio_delta(self.client.decode_output_b64(event.get("delta") or ""))
            return

        if etype == "decision.event":
            await self._on_decision(event)
            return

        if etype in ("session.input_transcript.delta", "session.output_transcript.delta"):
            role = "user" if etype.startswith("session.input") else "assistant"
            delta = event.get("delta") or event.get("text") or ""
            if role == "assistant" and self._barge_drop:
                # Клиент перебил, звук этих слов в линию не идёт: в диалог и стенограмму их не пишем
                self._dropped_text += delta
                return
            self.transcript.add(role, delta, event.get("start_ms"), event.get("end_ms"))
            self._log_transcript(role, delta)
            if role == "user" and delta.strip():
                now = time.time()
                self._user_spoke_at = now
                self._last_user_voice_at = now
                if re.search(r"[^\W\d_]", delta):
                    self.barge.words_heard()
                # «Стоп», «подождите», «азыр токто» поверх агента — сразу замолчать (не ждём Decisions).
                # Смотрим только новый кусок реплики: одно «токто» не должно глушить и следующий ответ.
                m = _STOP_TALK_RE.search(self._log_buf.get("user") or "", self._stop_scan_from)
                if m:
                    self._stop_scan_from = m.end()
                    if self._agent_audible(now) or self._barge_drop:
                        await self._on_stop_request("words", now)
            await self.emit({"type": "transcript.delta", "role": role, "delta": delta,
                             "start_ms": event.get("start_ms"), "end_ms": event.get("end_ms")})
            return

        if etype == "live.function_call":
            await self._on_function_call(event)
            return

        if etype == "session.delegation.created":
            self._backend_at = time.time()
            self.delegations += 1
            d = event.get("delegation") or {}
            _log(f"delegation #{self.delegations} created: id={d.get('id')} target={d.get('target')}")
            if self.call_log:
                self.call_log.add("llm", f"Голосовая модель передала запрос бэкенду ({self.client.delegation_model})")
            return

        if etype == "response.event":
            self._backend_at = time.time()
            inner = event.get("event") or {}
            if inner.get("type") == "response.output_text.delta":
                self.backend_text += inner.get("delta") or ""
            elif inner.get("type") in ("response.completed", "response.done"):
                if self.backend_text:
                    _log(f"backend: {self.backend_text[:200]}")
                    self.backend_text = ""
            return

        if etype == "session.usage.updated":
            usage = event.get("usage") or {}
            ctx = event.get("context_window") or {}
            await self.emit({"type": "usage", "seconds": usage.get("seconds"),
                             "context_usage_ratio": ctx.get("usage_ratio")})
            return

        if etype == "session.closed":
            _log(f"session.closed reason={event.get('reason')} usage={event.get('usage')}")
            if self.call_log:
                self.call_log.add("session", f"GPT-Live закрыл сессию: {event.get('reason') or '—'}")
            self.stop_event.set()
            return

        if etype == "error":
            err = event.get("error") or {}
            client_event_id = str(err.get("client_event_id") or event.get("client_event_id") or "")
            if is_decision_error(err):
                # Звонок af6e4d6a (10.11.2026): «decision_failed: Decision sampling failed» — сбой ОДНОГО фонового
                # решения Native Decisions (настроение/прощание). Разговор он не задевает, но раньше уходил в мост
                # как ошибка хендлера: журнал помечал ERROR и сам звонок («Звонок завершён … handler_error»).
                self.decision_errors += 1
                if self.call_log and self.decision_errors == 1:
                    self.call_log.add("session", "Подсказка Decisions на одну реплику не посчиталась (decision_failed) "
                                      "— на разговор не влияет")
                return
            self.errors += 1
            if client_event_id.startswith(_QUIET_ERROR_PREFIXES):
                return  # уже в логе клиента; пользователю показывать нечего
            if self.call_log:
                self.call_log.add("error", f"Ошибка GPT-Live: {err.get('code') or ''} {err.get('message') or ''}".strip(),
                                  level="error")
            await self.emit({"type": "error", "error": {
                "code": err.get("code") or "live_error",
                "message": err.get("message") or json.dumps(event, ensure_ascii=False)[:300],
            }})
            return
        # session.started / *.appended / input_audio.muted и прочее клиенту не нужны

    # ------------------------------------------------------------------ Native Decisions
    async def _on_decision(self, event: Dict[str, Any]) -> None:
        inner = event.get("event") or {}
        if inner.get("type") != "decision.completed":
            return
        answers = {a.get("name"): a.get("choice") for a in (inner.get("decision") or {}).get("answers") or []
                   if isinstance(a, dict)}
        if not answers:
            return
        self.decisions += 1
        intent = answers.get("caller_intent") or "none"
        mood = answers.get("caller_mood") or "neutral"
        now = time.time()
        # Звонок f9b4a269: «Азыр токтотосу» («остановись сейчас») Decisions принял за прощание — хендлер начал ждать
        # тишины, чтобы положить трубку. Просьба замолчать — не прощание.
        recent_user = (self._log_buf.get("user") or "") + " " + self._last_user_text
        if intent == "goodbye" and _STOP_TALK_RE.search(recent_user):
            intent = "stop_talking"
        if intent == "stop_talking":
            # Звонок c03e8773 (05.12.2026): агент перечислял меню, клиент перебил вопросом «так, с какой у вас сет?» —
            # Decisions назвал это stop_talking, и агент до конца звонка отвечал «угу / хорошо», не советовал и не
            # допродавал. Перебить вопросом — не «замолчи»: короткие ответы до конца звонка — только если в словах
            # клиента есть просьба замолчать или жалоба («подождите», «много говорите», «токтоңуз»).
            asked = bool(_STOP_TALK_RE.search(recent_user))
            if self.call_log and "stop_talking" not in self._intents_done:
                self.call_log.add("session", "Клиент просит замолчать / дать сказать (Decisions) — это не прощание"
                                  if asked else "Клиент заговорил поверх агента (Decisions) — агент замолкает и "
                                  "слушает; короткие ответы не включаем: просьбы замолчать в словах клиента нет")
            self._intents_done.add("stop_talking")
            await self._on_stop_request("decisions", now, lock=asked)
            if asked:
                # «Много говоришь», «не слушаешь» — и когда агент уже замолчал: до конца звонка отвечать коротко
                await self._lock_brevity("клиент просит говорить меньше и слушать")
            await self._on_cue(answers.get("caller_cue") or "none", now)
            return

        if intent == "answering_machine":
            if (self._is_phone() and self.direction == "outbound" and now - self.started_at < AMD_WINDOW_SEC
                    and "answering_machine" not in self._intents_done):
                self._intents_done.add("answering_machine")
                _log(f"decisions: answering machine suspected (hangup={'on' if AMD_HANGUP else 'off'})", "WARNING")
                if self.call_log:
                    self.call_log.add("session", "Похоже, ответил автоответчик (Decisions)"
                                      + ("; кладём трубку" if AMD_HANGUP else "; трубку не кладём — режим проверки"))
                if AMD_HANGUP and not self._hangup_sent:
                    self._hangup_sent = True
                    await self.emit({"type": "call.hangup", "reason": "answering_machine"})
            return

        if intent == "goodbye":
            # Прощание на любом языке (регулярка знает не все кыргызские формы): дальше — та же
            # логика автозавершения, что и по тексту (_should_auto_hangup ждёт тишины клиента)
            if self._is_phone() and not self._hangup_sent and self._farewell_at is None:
                if self.call_log:
                    self.call_log.add("session", "Прощание клиента (Decisions): ждём тишины, чтобы завершить звонок")
                self._farewell_at = now
                self._caller_farewell_at = now
        elif intent == "wants_language" or (intent == "wants_human" and self._is_language_request(now)):
            # «Бизге кыргызча сүйлөй турган адам керек» (звонок a128fccf) — просьба о ЯЗЫКЕ, не о менеджере:
            # подсказку «передай менеджеру» не даём, язык закрепляет LanguageLock.
            if "language_request" not in self._intents_done:
                self._intents_done.add("language_request")
                if self.call_log:
                    self.call_log.add("session", "Клиент просит другой язык (не менеджера) — подсказку «передай "
                                      "менеджеру» не даём")
            if self.lang_lock.locked is None:
                # Звонок d639b60a (05.12.2026): «Актёрской сможешь общаться?» (= «Кыргызской…») — Decisions понял, что
                # клиент просит ДРУГОЙ язык, а язык закрепился только через полторы минуты. Какой «другой» — по тому,
                # на чём сейчас говорит агент: говорил по-русски — кыргызский, по-кыргызски — русский.
                said = self._log_buf.get("user") or self._last_user_text
                last_reply = self._assistant_turns[-1] if self._assistant_turns else ""
                target = "ky" if (is_kyrgyz_speech(said) or not is_kyrgyz_speech(last_reply)) else "ru"
                self.lang_lock.reason = "speech" if is_kyrgyz_speech(said) else "request"
                self.lang_lock.locked = target
                await self._lock_language(target)
        elif intent in INTENT_HINTS and intent not in self._intents_done:
            self._intents_done.add(intent)
            _log(f"decisions: intent {intent}")
            if self.call_log:
                self.call_log.add("session", f"{INTENT_LOG[intent]} (Decisions)")
            await self.client.append_thinking(INTENT_HINTS[intent])

        await self._on_cue(answers.get("caller_cue") or "none", now)

        # Подсказку, придержанную интервалом, не теряем: настроение запоминаем только когда
        # подсказка ушла (или клиент снова спокоен), следующее решение попробует ещё раз
        streak = self._mood_seen[1] + 1 if self._mood_seen[0] == mood else 1
        self._mood_seen = (mood, streak)
        if mood != self._mood:
            if mood not in MOOD_HINTS:
                self._mood = mood
            elif mood == "confused" and (self.lang_lock.locked or (self.call_log and self.call_log.user_turns < 2)):
                # начало звонка или язык уже сменили — «непонимание» здесь почти всегда язык/расшифровка
                pass
            elif streak >= MOOD_CONFIRM.get(mood, 1) and now - self._mood_hint_at >= MOOD_HINT_GAP_SEC.get(mood, 45.0):
                self._mood = mood
                self._mood_hint_at = now
                _log(f"decisions: caller mood {mood}")
                if self.call_log:
                    self.call_log.add("session", f"Настроение клиента: {mood} (Decisions) — подсказка голосовой модели")
                await self.client.append_thinking(MOOD_HINTS[mood])

    def _is_language_request(self, now: float) -> bool:
        recent = (self._log_buf.get("user") or "") + " " + self._last_user_text
        return mentions_language(recent) or (self.lang_lock.last_request_at and now - self.lang_lock.last_request_at < 20)

    async def _on_cue(self, cue: str, now: float) -> None:
        """Шутка / проблема / хорошая новость клиента → подсказка живой реакции (не озвучивается)."""
        if cue not in CUE_HINTS or self._farewell_at is not None or self.emotion_hints >= CUE_MAX_PER_CALL:
            return
        if now - self._cue_hint_at.get(cue, 0.0) < CUE_HINT_GAP_SEC:
            return
        if self._cue_hint_at and now - max(self._cue_hint_at.values()) < CUE_ANY_GAP_SEC:
            return
        self._cue_hint_at[cue] = now
        self.emotion_hints += 1
        _log(f"decisions: caller cue {cue}")
        if self.call_log:
            self.call_log.add("session", f"Клиент {CUE_LOG[cue]} (Decisions) — подсказка живой реакции голосу")
        await self.client.append_thinking(CUE_HINTS[cue])

    def _hangup_refusal(self, raw_arguments: Any) -> Optional[str]:
        """
        Можно ли сейчас класть трубку. None — можно; строка — почему нельзя (её прочтёт модель).

        Звонок 25.10.2026: клиент говорил «давайте к десяти напиши мне… на этом номере есть Telegram», а
        модель в это время вызвала hangup_call(conversation_completed) — через 12 с связь оборвалась на
        полуслове. Правила — hangup_refusal_text (07.11.2026: прощание самого агента и reason=user_request без
        слов клиента больше не дают положить трубку).
        """
        if not self._is_phone():
            return None
        args = raw_arguments
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except json.JSONDecodeError:
                args = {}
        reason = str((args or {}).get("reason") or "")
        last_user_text = ""
        for t in reversed(self.transcript.turns()):
            if t["role"] == "user":
                last_user_text = t["text"]
                break
        return hangup_refusal_text(reason, last_user_text, self._caller_farewell_at, self._last_user_voice_at,
                                   self._last_audio_at)

    async def _on_function_call(self, event: Dict[str, Any]) -> None:
        self._backend_at = time.time()
        name = event.get("name") or ""
        call_id = event.get("call_id")
        if event.get("delegation_id"):
            self._tool_delegations.add(event.get("delegation_id"))
        normalized = normalize_function_name(name) or name
        if not normalized or not call_id:
            _log(f"function call without name/call_id: {event}", "ERROR")
            return

        if normalized not in self.client.enabled_functions:
            _log(f"unauthorized function {normalized}", "WARNING")
            await self.emit({"type": "function_call.error", "function": normalized,
                             "error": f"Function {normalized} not activated"})
            await self.client.send_function_result(call_id, {"error": f"Function {normalized} not allowed",
                                                             "status": "error"})
            return

        if normalized == "hangup_call":
            refusal = self._hangup_refusal(event.get("arguments"))
            if refusal:
                self.hangup_rejections += 1
                _log(f"hangup_call rejected: {refusal[:90]}", "WARNING")
                if self.call_log:
                    self.call_log.add("session", "Завершение звонка отклонено: клиент ещё не попрощался и недавно "
                                                 "говорил — звонок продолжается", level="warning")
                await self.client.send_function_result(call_id, {"success": False, "status": "rejected",
                                                                 "message": refusal})
                return

        # Одно прощание (этап 5): уже попрощался в этой реплике → ответ функции «молчи», адаптер кладёт трубку, как
        # только доиграет текущая речь; не попрощался → одна короткая фраза прощания, потом трубка
        farewell_said: Optional[bool] = None
        if normalized == "hangup_call" and self._is_phone():
            farewell_said = self.farewells.said(self._last_user_voice_at)
            if self.call_log:
                self.call_log.add("session", "hangup_call: агент уже попрощался — трубка, как только договорит, "
                                             "второе прощание не нужно" if farewell_said else
                                  "hangup_call: агент ещё не попрощался — одна короткая фраза прощания, потом трубка")
        hangup_extra = {"farewell_said": farewell_said} if farewell_said is not None else {}

        # SIP-адаптер по этому событию (function == hangup_call) запускает прощание → hangup
        await self.emit({"type": "function_call.started", "function": normalized, "function_call_id": call_id,
                         **hangup_extra})

        arguments = event.get("arguments") or {}
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError as exc:
                await self.emit({"type": "error", "error": {"code": "function_args_error", "message": str(exc)}})
                await self.client.send_function_result(call_id, {"error": f"bad arguments: {exc}", "status": "error"})
                return

        self.function_calls += 1
        if self.call_log:
            self.call_log.functions += 1
            self.call_log.add("function", f"Вызов функции {normalized}",
                              arguments=json.dumps(arguments, ensure_ascii=False, default=str)[:500])
        await self.emit({"type": "function_call.executing", "function": normalized, "function_call_id": call_id,
                         "arguments": arguments, "async_execution": True, **hangup_extra})

        user_text = ""
        for t in reversed(self.transcript.turns()):
            if t["role"] == "user":
                user_text = t["text"]
                break

        self._track(execute_and_send_function_result(
            openai_client=self.client,
            websocket=_EventTap(self.ws, self._on_function_event) if self.call_log else self.ws,
            function_call_id=call_id,
            function_name=normalized,
            arguments=arguments,
            context={
                "assistant_config": self.assistant,
                "client_id": self.client_id,
                "db_session": self.db,
                "websocket": self.ws,
                "provider": "openai",
                "live_session_id": self.client.session_id,
                "farewell_said": farewell_said,
            },
            user_transcript=user_text,
        ))

    def _on_function_event(self, data: Dict[str, Any]) -> None:
        """Результат функции → журнал звонка (те же записи, что у Eleven)."""
        mtype = data.get("type")
        name = data.get("function")
        if mtype == "function_call.completed":
            result = data.get("result")
            text = json.dumps(result, ensure_ascii=False, default=str) if result is not None else ""
            failed = isinstance(result, dict) and bool(result.get("error"))
            if failed:
                self.call_log.function_errors += 1
            secs = data.get("execution_time")
            if isinstance(secs, (int, float)):
                self.function_times.append((name or "?", float(secs)))
            self.call_log.add("function", f"Функция {name} {'вернула ошибку' if failed else 'выполнена'}"
                              + (f" за {secs:.2f} с" if isinstance(secs, (int, float)) else ""),
                              level="warning" if failed else "info", result=text[:500] or None)
        elif mtype in ("function_call.error", "function_call.delivery_error"):
            self.call_log.function_errors += 1
            self.call_log.add("function", f"Функция {name or ''} — ошибка: {data.get('error')}", level="error")

    # ------------------------------------------------------------------ client loop
    async def handle_client_messages(self) -> None:
        while not self.stop_event.is_set():
            message = await self.ws.receive()
            if message.get("type") == "websocket.disconnect":
                raise WebSocketDisconnect(code=1000)
            if "bytes" in message and message["bytes"] is not None:
                await self.emit({"type": "binary.ack"})
                continue
            text = message.get("text")
            if not text:
                continue
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                continue
            mtype = data.get("type", "")

            if mtype == "input_audio_buffer.append":
                audio = data.get("audio")
                if audio and self.client.is_connected:
                    # Темп входящего аудио держим ≤1.2x реального (лимит GPT-Live) всплесками
                    # до AUDIO_BURST_CAP. Устаревшее аудио из очереди (накопилось при задержке
                    # хендлера) обгоняет темп — такой кусок пропускаем, иначе OpenAI роняет всю
                    # пачку (input_audio_rate_limit_exceeded) и разговор рвётся.
                    dur = (len(audio) * 3 / 4) / 2 / self.client.io_rate
                    now = time.time()
                    if self._audio_last_ts is not None:
                        self._audio_allowance = min(
                            AUDIO_BURST_CAP, self._audio_allowance + (now - self._audio_last_ts) * 1.2)
                    self._audio_last_ts = now
                    if dur > self._audio_allowance:
                        continue
                    self._track_input_level(audio)
                    audio = self._gate_input(audio, dur)
                    if await self.client.send_audio_b64(audio):
                        self._audio_allowance -= dur
                        self.audio_chunks_in += 1
                    if self._barge_pending:
                        source, self._barge_pending = self._barge_pending, ""
                        await self._hard_barge_in(source, now)
                continue
            if mtype == "ping":
                await self.emit({"type": "pong"})
            elif mtype == "session.update":
                await self.emit({"type": "session.update.ack", "event_id": data.get("event_id")})
            elif mtype in ("input_audio_buffer.commit", "input_audio_buffer.clear", "response.cancel",
                           "interruption.manual"):
                # Модель full-duplex сама управляет ходом реплик; клиенту отвечаем, чтобы он не ждал
                await self.emit({"type": f"{mtype}.ack", "event_id": data.get("event_id"), "note": "full_duplex"})
            elif mtype in ("audio_playback.stopped", "speech.user_started", "speech.user_stopped"):
                pass
            elif mtype == "session.close":
                _log("client requested session close")
                self.stop_event.set()
                return
            elif mtype == "screen.context":
                _log("screen.context ignored: gpt-live-1 has no image input", "WARNING")
            elif mtype == "input_text":
                text_in = (data.get("text") or "").strip()
                if text_in:
                    # start_ms у Live отсчитывается от начала сессии — кладём в ту же шкалу
                    self.transcript.add("user", text_in, int((time.time() - self.started_at) * 1000), None)
                    await self.client.append_instructions(
                        f"Собеседник написал текстом: «{text_in[:1500]}». Ответь на это вслух.")

    # ------------------------------------------------------------------ run
    async def run(self) -> None:
        started = time.time()
        live_task = asyncio.create_task(self.handle_live_events())
        watch_task = asyncio.create_task(self._speech_watch())
        client_task = asyncio.create_task(self.handle_client_messages())
        stop_task = asyncio.create_task(self.stop_event.wait())
        reason = "unknown"
        try:
            await self.greet()
            done, _ = await asyncio.wait({live_task, client_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
            if client_task in done:
                exc = client_task.exception() if not client_task.cancelled() else None
                if isinstance(exc, (WebSocketDisconnect, ConnectionClosed)) or exc is None:
                    reason = "client_disconnected"
                    _log(f"client disconnected: {self.client_id}")
                else:
                    reason = "client_error"
                    _log(f"client loop error: {exc}", "ERROR")
            elif live_task in done:
                reason = "live_closed"
            else:
                reason = "stopped"
        except Exception as exc:
            reason = "error"
            _log(f"session error: {exc}\n{traceback.format_exc()}", "ERROR")
        finally:
            self.stop_event.set()
            if self.on_session_end is not None:
                try:
                    await self.on_session_end()
                except Exception as exc:
                    _log(f"on_session_end failed: {exc}", "ERROR")
            if self.assistant_speaking:
                self.assistant_speaking = False
                if reason != "client_disconnected":
                    await self.emit({"type": "assistant.speech.ended", "timestamp": time.time()})
            self.closed = True  # дальше клиенту ничего не шлём
            for role in ("user", "assistant"):
                self._flush_log(role)
            self._log_repeat_summary()
            # 1. Закрыть сессию у OpenAI (дождаться session.closed с итоговым usage)
            closed = None
            close_started = time.time()
            try:
                closed = await self.client.close()
            except Exception as exc:
                _log(f"client.close error: {exc}", "WARNING")
            self.close_seconds = time.time() - close_started
            for task in (live_task, watch_task, client_task, stop_task, *self._tasks):
                if not task.done():
                    task.cancel()
            await asyncio.gather(live_task, watch_task, client_task, stop_task, *self._tasks, return_exceptions=True)

            usage_seconds = None
            if closed and isinstance(closed.get("usage"), dict):
                usage_seconds = closed["usage"].get("seconds")
            elif self.client.last_usage:
                usage_seconds = self.client.last_usage.get("seconds")
            elapsed = time.time() - started

            # 2. Диалог в conversations (ждём запись: SIP-роутер тегирует звонок сразу после хендлера)
            pairs = self.transcript.pairs()
            saved = 0
            if pairs:
                saved = await _save_dialog(str(self.assistant.id), self.client.dialog_session_id or self.client_id, pairs,
                                           usage_seconds if usage_seconds is not None else elapsed,
                                           self.client.conversation_record_id, self.client.model,
                                           conversation_model=self.client.conversation_model)
                sheet_id = getattr(self.assistant, "google_sheet_id", None)
                if sheet_id:
                    for p in pairs:
                        if p["user"] or p["assistant"]:
                            spawn(async_save_to_google_sheets(
                                sheet_id=sheet_id, user_message=p["user"], assistant_message=p["assistant"],
                                function_result=None, conversation_id=self.client.conversation_record_id,
                                context="Live dialog",
                            ))
            _log(
                f"session {self.client_id} finished ({reason}): {elapsed:.1f}s, live_usage={usage_seconds}s, "
                f"close_reason={(closed or {}).get('reason')}, audio_in={self.audio_chunks_in} chunks, "
                f"audio_out={self.audio_bytes_out / (self.client.io_rate * 2):.1f}s in {self.audio_deltas_out} deltas "
                f"(first after {'-' if self._first_audio_at is None else f'{self._first_audio_at - self.started_at:.2f}s'}), "
                f"delegations={self.delegations}, "
                f"functions={self.function_calls}, errors={self.errors}, dialog_pairs={len(pairs)} saved={saved}"
            )
            if self.call_log:
                self.call_log.add(
                    "session",
                    f"Сессия завершена ({reason}): {elapsed:.1f} с, GPT-Live {usage_seconds if usage_seconds is not None else '—'} с, "
                    f"озвучено {self.audio_bytes_out / (self.client.io_rate * 2):.1f} с, обращений к бэкенду {self.delegations}, "
                    f"реплик в диалоге {len(pairs)}",
                )
                self._log_diagnostics(elapsed)
                if self._owns_call_log:
                    await self.call_log.save()
            await self._send_webhook()

    async def _send_webhook(self) -> None:
        """Итоговый webhook conversation.completed владельцу ассистента (как у Realtime-хендлера)."""
        if not getattr(self.assistant, "user_id", None):
            return
        try:
            from backend.db.session import SessionLocal
            from backend.services.webhook_notification import send_webhook_safe

            db = SessionLocal()
            try:
                user = db.query(User).get(self.assistant.user_id)
                if user and user.has_webhook_config():
                    await send_webhook_safe(
                        db=db,
                        webhook_url=user.webhook_url,
                        webhook_enabled=user.webhook_enabled,
                        source="sip_call" if self.telephony else "web_chat",
                        session_id=self.client.dialog_session_id or self.client_id,
                        assistant_id=str(self.assistant.id),
                        assistant_name=self.assistant.name,
                        assistant_type=self.assistant_type,
                        caller_number=None,
                        call_direction=None,
                        duration_seconds=None,
                        call_cost=None,
                        record_url=None,
                    )
            finally:
                db.close()
        except Exception as exc:
            _log(f"webhook error: {exc}", "ERROR")


# ----------------------------------------------------------------------
# Точка входа
# ----------------------------------------------------------------------
async def handle_live_websocket_connection(websocket: WebSocket, assistant_id: str, db: Session) -> None:
    """Точка входа для /ws/{assistant_id}, /ws/demo и SIP-адаптера (SIP_HANDLERS["openai"])."""
    client_id = str(uuid.uuid4())
    registered_key: Optional[str] = None

    async def fail(code: str, message: str, ws_code: int = 1008, extra: Optional[Dict[str, Any]] = None) -> None:
        _log(f"{code}: {message} (assistant {assistant_id})", "WARNING")
        try:
            await websocket.send_json({"type": "error", "error": {"code": code, "message": message, **(extra or {})}})
            await websocket.close(code=ws_code)
        except Exception:
            pass

    try:
        await websocket.accept()

        if assistant_id == "demo":
            assistant = db.query(AssistantConfig).filter(AssistantConfig.is_public.is_(True)).first()
            if not assistant:
                assistant = db.query(AssistantConfig).first()
        else:
            try:
                assistant = db.query(AssistantConfig).get(uuid.UUID(assistant_id))
            except ValueError:
                assistant = db.query(AssistantConfig).filter(AssistantConfig.id.cast(str) == assistant_id).first()
        if not assistant:
            await fail("assistant_not_found", "Assistant not found")
            return

        registered_key = str(assistant.id)
        active_live_connections.setdefault(registered_key, []).append(websocket)

        # Владелец: подписка и ключ OpenAI (GPT-Live и бэкенд делегирования работают на ключе владельца)
        api_key = None
        if assistant.user_id:
            user = db.query(User).get(assistant.user_id)
            if user:
                if not user.is_admin and user.email != "amanat.aichat@gmail.com":
                    from backend.services.user_service import UserService
                    sub = await UserService.check_subscription_status(db, str(user.id))
                    if not sub.get("active"):
                        code = "TRIAL_EXPIRED" if sub.get("is_trial") else "SUBSCRIPTION_EXPIRED"
                        msg = "Ваш пробный период истек" if sub.get("is_trial") else "Ваша подписка истекла"
                        await fail(code, msg, extra={"subscription_status": sub, "requires_payment": True})
                        return
                api_key = user.openai_api_key
        if not api_key:
            await fail("no_api_key", "OpenAI API key required")
            return

        telephony = bool(getattr(assistant, "telephony_mode", False))
        voice_override = None
        try:
            voice_override = websocket.query_params.get("voice")
        except Exception:
            pass

        client = OpenAILiveClient(api_key, assistant, client_id, db, audio_rate=LIVE_AUDIO_RATE,
                                  voice_override=voice_override, telephony=telephony,
                                  greeting=assistant.greeting_message or DEFAULT_GREETING,
                                  **live_media_options(assistant))
        connect_started = time.time()
        if not await client.connect():
            await fail("openai_connection_failed", f"Failed to open {LIVE_MODEL} session", 1011)
            return
        if client.model_fallback_reason:
            _log(f"model {LIVE_MODEL} rejected, using {client.model}: {client.model_fallback_reason}", "WARNING")
        if client.delegation_fallback_reason:
            _log(f"delegation model rejected, using {client.delegation_model}: {client.delegation_fallback_reason}",
                 "WARNING")
        _log(f"session {client_id} started in {time.time() - connect_started:.2f}s: model={client.model} assistant={assistant.id} "
             f"'{assistant.name}' voice={client.voice} telephony={telephony} functions={client.enabled_functions} "
             f"conversation_record={client.conversation_record_id}")

        await websocket.send_json({
            "type": "connection_status",
            "status": "connected",
            "provider": "openai",
            "transport": client.model,
            "model": client.model,
            "backend_model": client.delegation_model,
            "message": f"Connected to OpenAI {client.model} (full-duplex)",
            "full_duplex": True,
            "audio_rate": client.io_rate,
            "voice": client.voice,
            "voices": LIVE_VOICES,
            "session_id": client.session_id,
            "client_id": client_id,
            "functions_enabled": len(client.enabled_functions),
            "google_sheets": bool(getattr(assistant, "google_sheet_id", None)),
            "telephony": telephony,
            "enable_vision": False,
            "greeting_message": assistant.greeting_message or DEFAULT_GREETING,
        })

        session = LiveVoiceSession(websocket, assistant, client, db, client_id, telephony=telephony)
        release_connection(db, f"live {client_id}")  # разговор идёт без открытой транзакции
        await session.run()

    except WebSocketDisconnect:
        _log(f"client disconnected before start: {client_id}")
    except Exception as exc:
        _log(f"fatal: {exc}\n{traceback.format_exc()}", "ERROR")
        try:
            await websocket.send_json({"type": "error", "error": {"code": "server_error", "message": "Internal server error"}})
        except Exception:
            pass
    finally:
        if registered_key:
            conns = active_live_connections.get(registered_key, [])
            if websocket in conns:
                conns.remove(websocket)
        try:
            await websocket.close()
        except Exception:
            pass
