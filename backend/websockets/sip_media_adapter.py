"""
Адаптер между мостом SIP-шлюза и браузерными голосовыми хендлерами.

Мост (infra/sip-gateway/bridge/bridge.py) открывает на бэкенд WebSocket
/ws/sip/{call_id}: первым сообщением шлёт JSON "start", дальше бинарные кадры
PCM16 8 кГц (320 байт = 20 мс). Обратно ждёт бинарные кадры PCM16 8 кГц и
текстовые команды {"type":"clear"|"hangup"|"mark"}.

Браузерные хендлеры (handler_live / handler_gemini / handler_fish) ждут объект с
интерфейсом FastAPI WebSocket и JSON-протокол виджета:
    клиент → {"type":"input_audio_buffer.append","audio":"<base64 PCM16>"}
    сервер → {"type":"response.audio.delta","delta":"<base64 PCM16 24 кГц>"}
    плюс события speech.started / conversation.interrupted / function_call.* ...

`HandlerSocket` притворяется WebSocket'ом для хендлера и переводит один
протокол в другой, включая ресемплинг 8 кГц ↔ 24 кГц (OpenAI, Fish) или 8 → 16 кГц
на вход и 24 → 8 кГц на выход (Gemini). Так телефонный звонок проходит через ту
же логику функций, транскриптов и записи диалогов, что и виджет.

OpenAI (GPT-Live) отдаёт аудио в реальном темпе, а не быстрее реального времени:
очередь у моста почти пуста, и любой сетевой джиттер слышен как провал. Поэтому
для провайдеров из OUTBOUND_CUSHION_MS адаптер придерживает начало каждой
реплики на N мс и только потом отдаёт поток мосту — у пейсера моста появляется
запас. Перебивания у GPT-Live обрабатывает сама модель (событий VAD нет).
"""

import asyncio
import audioop
import base64
import json
import time
from typing import Any, Dict, Optional, Tuple

from fastapi import WebSocket, WebSocketDisconnect

from backend.core.config import settings
from backend.core.logging import get_logger
from backend.websockets.call_log import CallLogRecorder

logger = get_logger(__name__)

try:
    import numpy
except ImportError:  # без numpy ресемплинг деградирует до ratecv, но звонки идут
    numpy = None
    logger.warning("[SIP-MEDIA] numpy недоступен: ресемплинг без фильтра, возможен шум в трубке")

# Полоса телефонного канала G.711. Фильтруем по ней перед сменой частоты дискретизации.
ANTIALIAS_CUTOFF_HZ = 3400
ANTIALIAS_TAPS = 63

PHONE_RATE = 8000
# Звонок WhatsApp (infra/wa-call-gateway/) идёт широкой полосой: шлюз отдаёт и ждёт PCM16 16 кГц.
# Телефонная обработка (срез под G.711, PhoneVoice, G.711 у GPT-Live) к нему не применяется.
WHATSAPP_RATE = 16000
HANDLER_OUT_RATE = 24000  # хендлеры отдают 24 кГц (кроме GPT-Live на G.711, см. ниже)
# "openai_g711" — GPT-Live в формате G.711 μ-law 8 кГц: хендлер принимает и отдаёт PCM16 8 кГц,
# адаптер ничего не пересчитывает (кодирование μ-law делает клиент Live)
HANDLER_IN_RATE = {"openai": 24000, "openai_g711": 8000, "gemini": 16000, "fish": 24000, "eleven": 24000}
HANDLER_OUT_RATES = {"openai_g711": 8000}
# Размер порции входящего звука для хендлера, мс. Gemini Live лучше работает с порциями ~100 мс,
# чем с 50 сообщениями в секунду; OpenAI GPT-Live и Realtime (текстовый мозг Fish) спокойно принимают 20 мс.
INBOUND_BATCH_MS = {"openai": 20, "openai_g711": 20, "gemini": 100, "fish": 20, "eleven": 20}
# Запас (мс) перед началом отдачи реплики мосту — для провайдеров с выходом в реальном темпе (GPT-Live).
# 0 / отсутствие = отдавать сразу (Gemini, Fish шлют быстрее реального времени, мост сам буферизует).
OUTBOUND_CUSHION_MS = {"openai": 200, "openai_g711": 200}
# Пауза в потоке аудио, после которой следующая порция считается новой репликой и снова копит запас
OUTBOUND_IDLE_RESET_SEC = 0.6
# Адаптивный запас (ветка 1111-clean-system, жалоба «запинки, звук то пропадает»): GPT-Live отдаёт речь
# ровно в реальном темпе, и при задержке сети посреди фразы очередь моста пустеет — мост вставляет 20-мс
# кадры цифровой тишины прямо в слово (слышно как обрыв и щелчок). Адаптер оценивает очередь моста
# (отправлено − проиграно по часам); если она ушла в минус, это провал: запас на следующие реплики растёт на
# OUTBOUND_CUSHION_STEP_MS (до OUTBOUND_CUSHION_MAX_MS), а текущая фраза перед продолжением добирает
# OUTBOUND_REBUFFER_MS — один короткий провал вместо череды рывков. Число провалов — в «Логи звонка».
OUTBOUND_CUSHION_STEP_MS = 100
OUTBOUND_CUSHION_MAX_MS = 600
OUTBOUND_REBUFFER_MS = 120
OUTBOUND_UNDERRUN_TOLERANCE_SEC = 0.04
# Обрыв входящего звука от моста длиннее этого считается в диагностике пути звука
INBOUND_GAP_WARN_SEC = 0.3
INBOUND_VOICE_RMS = 300      # громче — голос (≈ −40 dBFS), для строки «Голос клиента» в журнале
# Сколько последнего звука клиента оставить, когда хендлер впервые начинает читать (остальное — устаревшее)
STALE_AUDIO_KEEP_SEC = 0.5

# Конец звонка (этап 5 ТЗ голосов, 04.12.2026: «одно прощание и сразу трубка»). После hangup_call адаптер ждал
# НОВОЕ начало речи агента до 8 с — модель либо прощалась второй раз, либо молчала, и клиент слушал тишину.
HANGUP_FAREWELL_START_WAIT_SEC = 5.0   # hangup_call без прощания: ждём начала прощальной фразы (было 8)
HANGUP_SPEECH_END_WAIT_SEC = 15.0      # hangup_call после прощания: ждём, пока агент договорит текущую фразу
OUT_VOICED_RMS = 300                   # громче — речь агента (для «агент договорил → трубка через N с»)
HANGUP_SLOW_SEC = 2.5                  # дольше — предупреждение в журнале звонка

# события хендлера, после которых нужно сбросить очередь воспроизведения у моста (перебивание)
BARGE_IN_EVENTS = {"speech.started", "conversation.interrupted", "response.cancelled"}
# события «пользователь договорил» (для замера задержки ответа модели)
USER_DONE_EVENTS = {"speech.stopped", "input.transcription", "input.transcription.complete",
                    "conversation.item.input_audio_transcription.completed"}
# события начала/конца речи ассистента
SPEECH_STARTED_EVENTS = {"assistant.speech.started"}
SPEECH_ENDED_EVENTS = {"assistant.speech.ended", "response.output_audio.done", "response.audio.done"}


class _LowPass:
    """Потоковый КИХ-фильтр НЧ (окно Хэмминга) с переносом хвоста между кадрами.

    Хвост обязателен: без него на стыке каждых 20 мс возникал бы разрыв, то есть
    щелчок 50 раз в секунду.
    """

    def __init__(self, rate: int, cutoff: int = ANTIALIAS_CUTOFF_HZ, taps: int = ANTIALIAS_TAPS) -> None:
        k = numpy.arange(taps) - (taps - 1) / 2.0
        h = numpy.sinc(2.0 * cutoff / rate * k) * numpy.hamming(taps)
        self.coeffs = (h / h.sum()).astype(numpy.float32)
        self._tail = numpy.zeros(taps - 1, dtype=numpy.float32)

    def __call__(self, samples):
        buf = numpy.concatenate((self._tail, samples))
        self._tail = buf[-(len(self.coeffs) - 1):]
        # "valid" даёт ровно len(samples) отсчётов, задержка (taps-1)/2 ≈ 1.3 мс
        return numpy.convolve(buf, self.coeffs, mode="valid")


class PhoneVoice:
    """
    Подготовка голоса ассистента к телефонной линии: срез НЧ + усиление + мягкий ограничитель.

    Запись звонка 27.10.2026 (сессия f50d0b4e): активный уровень агента −24 dBFS против −34 у клиента,
    пики −7 dBFS и 17 % энергии ниже 150 Гц. Телефонный канал (AMR/G.711, 300–3400 Гц) эти басы не
    передаёт, а маленький динамик на громкой связи на них хрипит и «бубнит». Срез — КИХ-фильтр ВЧ
    (спектральная инверсия НЧ), хвост между кадрами переносится, как у _LowPass, чтобы не было щелчков.
    Ограничитель: выше 0.7 полной шкалы — tanh-колено, пики не клиппуются при любом усилении.
    """

    TAPS = 129  # 8 кГц: переходная полоса ≈ 200 Гц, задержка 8 мс
    KNEE = 0.7 * 32767

    def __init__(self, rate: int = PHONE_RATE, highpass_hz: Optional[int] = None,
                 gain_db: Optional[float] = None) -> None:
        hp = settings.SIP_OUT_HIGHPASS_HZ if highpass_hz is None else highpass_hz
        gdb = settings.SIP_OUT_GAIN_DB if gain_db is None else gain_db
        self.gain = float(10 ** (gdb / 20.0))
        self._hp = None
        if numpy is not None and hp and 0 < hp < rate / 4:
            lp = _LowPass(rate, cutoff=hp, taps=self.TAPS)
            h = -lp.coeffs
            h[(self.TAPS - 1) // 2] += 1.0
            lp.coeffs = h.astype(numpy.float32)
            self._hp = lp
        self.enabled = numpy is not None and (self._hp is not None or abs(self.gain - 1.0) > 1e-3)

    def __call__(self, pcm: bytes) -> bytes:
        if not self.enabled or not pcm or len(pcm) % 2:
            return pcm
        try:
            x = numpy.frombuffer(pcm, dtype=numpy.int16).astype(numpy.float32)
            if self._hp is not None:
                x = self._hp(x)
            x *= self.gain
            over = numpy.abs(x) > self.KNEE
            if over.any():
                room = 32767 - self.KNEE
                v = x[over]
                x[over] = numpy.sign(v) * (self.KNEE + room * numpy.tanh((numpy.abs(v) - self.KNEE) / room))
            return numpy.clip(x, -32768, 32767).astype(numpy.int16).tobytes()
        except Exception as exc:  # обработка — улучшение, звук в линию важнее
            logger.warning(f"[SIP-MEDIA] PhoneVoice отключён после ошибки: {exc}")
            self.enabled = False
            return pcm


class Resampler:
    """Потоковый ресемплер PCM16 mono на audioop.ratecv с сохранением состояния между кадрами.

    audioop.ratecv — линейная интерполяция без фильтра, поэтому сам по себе он
    непригоден для смены частоты: при понижении 24 → 8 кГц всё, что выше 4 кГц
    (шипящие, придыхания синтеза), зеркалится обратно в голосовую полосу с той же
    громкостью и слышно как шум поверх речи; при повышении 8 → 24 кГц он так же
    порождает призвуки выше 4 кГц, которые слышит уже не абонент, а VAD модели.
    Поэтому фильтруем на большей из двух частот: при понижении — до прореживания,
    при повышении — после интерполяции.
    """

    def __init__(self, src_rate: int, dst_rate: int) -> None:
        self.src, self.dst = src_rate, dst_rate
        self._state = None
        self._filter = None
        if src_rate != dst_rate and numpy is not None:
            self._filter = _LowPass(max(src_rate, dst_rate), cutoff=antialias_cutoff(min(src_rate, dst_rate)))

    def __call__(self, pcm: bytes) -> bytes:
        if not pcm:
            return b""
        if self.src == self.dst:
            return pcm
        if self._filter is None:  # без numpy работаем как раньше, звонок важнее качества
            out, self._state = audioop.ratecv(pcm, 2, 1, self.src, self.dst, self._state)
            return out
        if self.src > self.dst:
            pcm = self._to_pcm(self._filter(self._to_samples(pcm)))
            out, self._state = audioop.ratecv(pcm, 2, 1, self.src, self.dst, self._state)
            return out
        out, self._state = audioop.ratecv(pcm, 2, 1, self.src, self.dst, self._state)
        return self._to_pcm(self._filter(self._to_samples(out)))

    @staticmethod
    def _to_samples(pcm: bytes):
        return numpy.frombuffer(pcm, dtype=numpy.int16).astype(numpy.float32)

    @staticmethod
    def _to_pcm(samples) -> bytes:
        return numpy.clip(samples, -32768, 32767).astype(numpy.int16).tobytes()


def antialias_cutoff(rate: int) -> int:
    """Срез фильтра при смене частоты: телефонная полоса для 8 кГц, чуть ниже Найквиста для широкой
    полосы (16 кГц WhatsApp → 7,4 кГц: иначе звонок WhatsApp обрезался бы до телефонных 3,4 кГц)."""
    if rate <= PHONE_RATE:
        return ANTIALIAS_CUTOFF_HZ
    return int(rate * 0.46)


class HandlerSocket:
    """
    Псевдо-WebSocket для голосового хендлера. Реальное соединение с мостом — `self.ws`.

    Использует ровно то подмножество интерфейса WebSocket, которое трогают хендлеры:
    accept(), receive(), send_json(), close(), headers.
    """

    # По умолчанию — линия оператора (SIP-мост, 8 кГц); звонок WhatsApp задаёт 16 кГц в конструкторе
    line_rate = PHONE_RATE
    channel = "phone"

    def __init__(self, ws: WebSocket, provider: str, call_id: str, on_event=None,
                 line_rate: int = PHONE_RATE, channel: str = "phone") -> None:
        self.ws = ws
        self.provider = provider
        self.call_id = call_id
        self.on_event = on_event  # необязательный колбэк(dict) для наблюдения за событиями хендлера
        # Линия: "phone" — оператор через SIP-мост (PCM16 8 кГц), "whatsapp" — шлюз звонков WhatsApp
        # (PCM16 16 кГц, без телефонной обработки голоса). Хендлеры и протокол одни и те же.
        self.channel = channel
        self.line_rate = int(line_rate or PHONE_RATE)
        self._queue: "asyncio.Queue[Optional[Dict[str, Any]]]" = asyncio.Queue()
        self._up = Resampler(self.line_rate, HANDLER_IN_RATE.get(provider, 24000))
        self._down = Resampler(HANDLER_OUT_RATES.get(self.provider, HANDLER_OUT_RATE), self.line_rate)
        self._voice = self._make_voice()
        in_rate = HANDLER_IN_RATE.get(provider, 24000)
        self._in_batch_bytes = int(in_rate * 2 * INBOUND_BATCH_MS.get(provider, 20) / 1000)
        self._in_buf = bytearray()
        self._in_batch_sec = INBOUND_BATCH_MS.get(provider, 20) / 1000
        self._cushion_bytes = int(self.line_rate * 2 * OUTBOUND_CUSHION_MS.get(provider, 0) / 1000)
        self._cushion_max = int(self.line_rate * 2 * OUTBOUND_CUSHION_MAX_MS / 1000)
        self._hold_target = self._cushion_bytes
        self._stream_t0 = 0.0           # когда мосту ушло начало текущего потока
        self._stream_sent = 0           # сколько байт этого потока отдано мосту
        self.underruns = 0              # провалы очереди моста посреди фразы
        self._out_hold = bytearray()
        self._out_streaming = False
        self._out_last_at = 0.0
        self._cushion_task: Optional[asyncio.Task] = None
        self._reader_task: Optional[asyncio.Task] = None
        self._hangup_task: Optional[asyncio.Task] = None
        self.closed = False
        self.hangup_sent = False
        self.ended_by_bridge = False
        self.end_reason: Optional[str] = None
        # Голосовая сессия (GPT-Live / Gemini Live / Voksy Voice) регистрирует здесь «закругли разговор» —
        # сторож звонка зовёт его перед пределом длительности (services/call_limits.py)
        self.wrap_up = None
        self.handler_error: Optional[Dict[str, Any]] = None
        self.frames_in = 0
        # Диагностика пути звука (14.11.2026, звонок 92ea0445: по записи клиент ждал ответа 4–5 с, а журнал
        # показывал 1,5–3 с). Вход: сколько звука клиента реально дошло и самые длинные обрывы между кадрами
        # моста; выход: насколько звук агента опережал проигрывание (очередь у моста = задержка для клиента).
        self.in_bytes = 0
        # Есть ли в звуке клиента голос (28.11.2026, звонок WhatsApp c4b0c0fd: звук шёл непрерывно, а модель
        # не услышала ни слова — по журналу нельзя было понять, пришла тишина или голос).
        self.in_voice_sec = 0.0
        self.gateway_stats: Optional[Dict[str, Any]] = None  # шлюз WhatsApp: кадров от WhatsApp / тишины
        self.in_peak_rms = 0
        self.in_zero_sec = 0.0
        self.in_first_at = 0.0
        self._in_last_at = 0.0
        self.in_gap_max = 0.0
        self.in_gaps_long = 0
        self.out_ahead_max = 0.0
        self._consuming = False
        self.stale_dropped_sec = 0.0
        self.in_backlog_max = 0.0       # с: звук клиента, ждавший в очереди перед моделью (хендлер не успевал)
        self.loop_stall_max = 0.0       # с: самое долгое «замирание» цикла событий воркера за звонок
        self._loop_task: Optional[asyncio.Task] = None
        self.frames_out = 0
        self.barge_ins = 0
        self.audio_bytes_out = 0
        self._last_delta_at = 0.0
        self._user_done_at = 0.0
        self._awaiting_reply = False
        self.reply_latencies: list = []
        self.started_at = time.time()
        self._speech_started = asyncio.Event()
        self._speech_ended = asyncio.Event()
        self._mark_hangup = asyncio.Event()
        # Конец звонка: когда доиграет отданный мосту звук (оценка по часам, мост играет 1:1), последняя РЕЧЬ агента,
        # метка «трубка» и звук модели после неё (в линию не идёт: трубка всё равно оборвала бы его на полуслове)
        self._play_end_est = 0.0
        self._voiced_end_est = 0.0
        self._hangup_kind: Optional[str] = None   # farewell | speech_end | drain | now
        self._hangup_mark_sent_at = 0.0
        self.after_mark_dropped_sec = 0.0
        self.hangup_at = 0.0

    def _make_voice(self):
        """Подготовка голоса к линии: телефону — срез НЧ и ограничитель (PhoneVoice), WhatsApp — как есть."""
        if self.line_rate != PHONE_RATE:
            return lambda pcm: pcm
        return PhoneVoice()

    @property
    def bytes_per_second(self) -> int:
        return self.line_rate * 2

    # ------------------------------------------------------------- lifecycle
    def start(self) -> None:
        self._reader_task = asyncio.create_task(self._read_bridge())
        self._loop_task = asyncio.create_task(self._watch_loop())
        try:  # сторож воркера: при замирании снимает стек — что держало звук (backend/core/loop_watchdog.py)
            from backend.core import loop_watchdog
            loop_watchdog.start()
        except Exception as exc:
            logger.debug(f"[SIP-MEDIA] loop watchdog not started: {exc}")

    async def _watch_loop(self) -> None:
        """Замирания цикла событий: пока цикл занят чужим кодом, звук клиента не уходит в модель."""
        loop = asyncio.get_running_loop()
        try:
            while not self.closed:
                t = loop.time()
                await asyncio.sleep(0.1)
                stall = loop.time() - t - 0.1
                if stall > self.loop_stall_max:
                    self.loop_stall_max = stall
        except asyncio.CancelledError:
            pass

    async def _read_bridge(self) -> None:
        """Читает реальный сокет моста и складывает сообщения для хендлера в очередь."""
        try:
            while not self.closed:
                raw = await self.ws.receive()
                if raw.get("type") == "websocket.disconnect":
                    self.ended_by_bridge = True
                    break
                if raw.get("bytes") is not None:
                    self.frames_in += 1
                    self._note_inbound(len(raw["bytes"]))
                    self._note_voice(raw["bytes"])
                    self._in_buf.extend(self._up(raw["bytes"]))
                    if len(self._in_buf) >= self._in_batch_bytes:
                        pcm = bytes(self._in_buf)
                        self._in_buf.clear()
                        # До первого чтения хендлер ещё подключается к модели — это не задержка разговора
                        backlog = self._queue.qsize() * self._in_batch_sec if self._consuming else 0.0
                        if backlog > self.in_backlog_max:
                            self.in_backlog_max = backlog
                        await self._queue.put({
                            "type": "websocket.receive",
                            "text": json.dumps({
                                "type": "input_audio_buffer.append",
                                "audio": base64.b64encode(pcm).decode("ascii"),
                            }),
                        })
                    continue
                text = raw.get("text")
                if not text:
                    continue
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    continue
                mtype = data.get("type")
                if mtype == "ended":
                    self.ended_by_bridge = True
                    self.end_reason = data.get("reason")
                    if self.channel == "whatsapp" and data.get("frames_in") is not None:
                        self.gateway_stats = {k: data.get(k) for k in ("frames_in", "silence_frames", "dropped_in")}
                    break
                if mtype == "mark" and data.get("name") == "hangup":
                    self._mark_hangup.set()
                    now = time.time()   # мост доиграл всё, что было до метки
                    self._play_end_est = min(self._play_end_est, now)
                    self._voiced_end_est = min(self._voiced_end_est, now)
                elif mtype == "dtmf":
                    logger.info(f"[SIP-MEDIA] call {self.call_id}: DTMF {data.get('digit')}")
                    call_log = CallLogRecorder.current()
                    if call_log is not None:
                        call_log.add("sip", f"DTMF {data.get('digit')}")
                elif mtype == "ping":
                    await self._send_text({"type": "pong"})
        except (WebSocketDisconnect, RuntimeError):
            self.ended_by_bridge = True
        except Exception as exc:
            logger.warning(f"[SIP-MEDIA] call {self.call_id}: bridge reader stopped: {exc}")
            self.ended_by_bridge = True
        finally:
            await self._queue.put(None)

    async def _send_text(self, data: Dict[str, Any]) -> None:
        if self.closed:
            return
        try:
            await self.ws.send_text(json.dumps(data))
        except Exception:
            pass

    def set_wrap_up(self, fn) -> None:
        self.wrap_up = fn

    async def hangup(self, reason: str = "backend_hangup") -> None:
        """Попросить мост положить трубку (один раз)."""
        if self.hangup_sent or self.ended_by_bridge:
            return
        self.hangup_sent = True
        self.hangup_at = time.time()
        self.end_reason = self.end_reason or reason
        call_log = CallLogRecorder.current()
        if call_log is not None:
            call_log.add("sip", "Бэкенд кладёт трубку", reason=reason)
            line = self.hangup_timing_line(reason)
            if line:
                call_log.add("sip", line[0], level="warning" if line[1] else "info")
        await self._send_text({"type": "hangup", "reason": reason})

    def hangup_timing_line(self, reason: str) -> Optional[Tuple[str, bool]]:
        """«Агент договорил → трубка через N с» — только когда трубку кладёт агент (прощание)."""
        if not reason.startswith("assistant") or not self._voiced_end_est:
            return None
        gap = self.hangup_at - self._voiced_end_est
        dropped = (f"; после метки «трубка» модель начала ещё фразу — в линию не пропущено "
                   f"{self.after_mark_dropped_sec:.1f} с звука") if self.after_mark_dropped_sec >= 0.2 else ""
        if gap < -0.3:
            return (f"Трубка положена, когда агенту оставалось договорить {-gap:.1f} с{dropped}", True)
        return (f"Конец звонка: агент договорил → трубка через {max(0.0, gap):.1f} с{dropped}",
                gap > HANGUP_SLOW_SEC)

    async def finish(self) -> None:
        """Завершить всё: трубка, задачи, реальный сокет. Вызывается после выхода хендлера."""
        if self._hangup_task and not self._hangup_task.done():
            self._hangup_task.cancel()
        if self._cushion_task and not self._cushion_task.done():
            self._cushion_task.cancel()
        if self._loop_task and not self._loop_task.done():
            self._loop_task.cancel()
        await self.hangup("handler_finished")
        self.closed = True
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
        try:
            await self.ws.close()
        except Exception:
            pass

    # ------------------------------------------------ WebSocket interface for the handler
    @property
    def headers(self):
        return self.ws.headers

    @property
    def query_params(self):
        return self.ws.query_params

    @property
    def client(self):
        return self.ws.client

    async def accept(self, *args, **kwargs) -> None:
        return None  # реальный сокет уже принят роутером

    async def receive(self) -> Dict[str, Any]:
        if not self._consuming:
            self._consuming = True
            self._drop_stale_audio()
        msg = await self._queue.get()
        if msg is None:
            raise WebSocketDisconnect(code=1000)
        return msg

    async def receive_text(self) -> str:
        msg = await self.receive()
        return msg.get("text", "")

    async def receive_json(self) -> Any:
        return json.loads(await self.receive_text())

    async def send_text(self, text: str) -> None:
        try:
            await self.send_json(json.loads(text))
        except json.JSONDecodeError:
            pass

    async def send_json(self, data: Dict[str, Any], mode: str = "text") -> None:
        if self.closed:
            return
        mtype = data.get("type", "")
        if self.on_event:
            try:
                self.on_event(data)
            except Exception:
                pass

        if mtype in USER_DONE_EVENTS:
            self._user_done_at = time.time()
            self._awaiting_reply = True
            return

        if mtype == "response.audio.delta":
            if self._awaiting_reply and self._user_done_at:
                latency = time.time() - self._user_done_at
                self._awaiting_reply = False
                self.reply_latencies.append(round(latency, 2))
                logger.info(f"[SIP-MEDIA] call {self.call_id}: {self.provider} reply latency {latency:.2f}s "
                            f"(user done -> first audio)")
            delta = data.get("delta") or ""
            if delta and self._hangup_mark_sent_at:
                # метка «трубка» уже у моста: этот звук трубка оборвала бы на полуслове — в линию не отдаём
                # (считаем только речь: GPT-Live шлёт и тишину)
                raw = base64.b64decode(delta)
                try:
                    if audioop.rms(raw, 2) >= OUT_VOICED_RMS:
                        self.after_mark_dropped_sec += len(raw) / 2 / HANDLER_OUT_RATES.get(self.provider,
                                                                                            HANDLER_OUT_RATE)
                except Exception:
                    pass
                return
            if delta:
                pcm = self._voice(self._down(base64.b64decode(delta)))
                if pcm:
                    self.frames_out += 1
                    self.audio_bytes_out += len(pcm)
                    self._last_delta_at = time.time()
                    await self._send_audio(pcm)
            return

        if mtype in BARGE_IN_EVENTS:
            self.barge_ins += 1
            since_delta = (time.time() - self._last_delta_at) if self._last_delta_at else -1
            logger.info(
                f"[SIP-MEDIA] call {self.call_id}: barge-in #{self.barge_ins} ({mtype}, {self.provider}), "
                f"{since_delta:.1f}s after last audio delta, {self.audio_bytes_out / self.bytes_per_second:.1f}s of audio sent so far"
            )
            await self._send_text({"type": "clear"})
            now = time.time()
            self._play_end_est = min(self._play_end_est, now)
            self._voiced_end_est = min(self._voiced_end_est, now)
            self._down = Resampler(HANDLER_OUT_RATES.get(self.provider, HANDLER_OUT_RATE), self.line_rate)
            self._voice = self._make_voice()
            self._out_hold.clear()
            self._out_streaming = False
            self._hold_target = self._cushion_bytes
            # Хендлер ждёт от клиента подтверждение остановки воспроизведения, как от браузера
            await self._queue.put({"type": "websocket.receive", "text": json.dumps({"type": "audio_playback.stopped"})})
            return

        if mtype in SPEECH_STARTED_EVENTS:
            self._speech_started.set()
            self._speech_ended.clear()
            return
        if mtype in SPEECH_ENDED_EVENTS:
            self._speech_ended.set()
            return

        if mtype == "call.hangup":
            # Хендлер понял, что разговор закончен (прощание + тишина, или hangup_call после прощания): кладём трубку,
            # не дожидаясь клиента. Ожидание новой фразы после hangup_call (_hangup_after_farewell, метка ещё не ушла)
            # хендлер может перебить: он лучше знает, что прощание уже сказано.
            if self.hangup_sent:
                return
            pending = self._hangup_task is not None and not self._hangup_task.done()
            if pending and self._hangup_kind == "farewell" and not self._hangup_mark_sent_at:
                self._hangup_task.cancel()
                pending = False
            if not pending:
                logger.info(f"[SIP-MEDIA] call {self.call_id}: handler requested hangup ({data.get('reason')})")
                if data.get("drain"):
                    # Gemini отдаёт звук быстрее реального времени: прощание ещё в очереди моста —
                    # сначала дожидаемся, пока оно проиграно, и только потом кладём трубку
                    self._hangup_kind = "drain"
                    self._hangup_task = asyncio.create_task(self._hangup_after_drain("assistant_auto_hangup"))
                else:
                    self._hangup_kind = "now"
                    self._hangup_task = asyncio.create_task(self.hangup("assistant_auto_hangup"))
            return

        if mtype in ("function_call.started", "function_call.executing"):
            if data.get("function") == "hangup_call" and self._hangup_task is None and not data.get("hangup_by_session"):
                if data.get("farewell_said"):
                    # агент уже попрощался: ждём только, пока договорит текущую фразу, новой не ждём
                    logger.info(f"[SIP-MEDIA] call {self.call_id}: assistant requested hangup after farewell")
                    self._hangup_kind = "speech_end"
                    self._hangup_task = asyncio.create_task(self._hangup_after_current_speech())
                else:
                    logger.info(f"[SIP-MEDIA] call {self.call_id}: assistant requested hangup")
                    self._speech_started.clear()
                    self._speech_ended.clear()
                    self._hangup_kind = "farewell"
                    self._hangup_task = asyncio.create_task(self._hangup_after_farewell())
            return

        if mtype == "error":
            self.handler_error = data.get("error") or data
            logger.warning(f"[SIP-MEDIA] call {self.call_id}: handler error {self.handler_error}")
            return
        # connection_status, транскрипты, acks и прочее телефону не нужны

    async def close(self, code: int = 1000, reason: Optional[str] = None) -> None:
        await self.hangup("handler_closed" if code == 1000 else f"handler_close_{code}")

    # ------------------------------------------------------------- outbound audio
    async def _send_audio(self, pcm: bytes) -> None:
        """Отдать кадр мосту; для провайдеров с запасом — сначала накопить начало реплики."""
        if not self._cushion_bytes:
            await self._send_bytes(pcm)
            return
        now = time.time()
        if self._out_streaming and now - self._out_last_at > OUTBOUND_IDLE_RESET_SEC:
            self._out_streaming = False  # пауза в речи: следующая реплика снова копит запас
            self._hold_target = self._cushion_bytes
        elif self._out_streaming and self._stream_queued(now) < -OUTBOUND_UNDERRUN_TOLERANCE_SEC:
            self._on_underrun(now)
        self._out_last_at = now
        if self._out_streaming:
            self._stream_sent += len(pcm)
            ahead = self._stream_queued(now)
            if ahead > self.out_ahead_max:
                self.out_ahead_max = ahead
            await self._send_bytes(pcm)
            return
        self._out_hold.extend(pcm)
        if len(self._out_hold) >= self._hold_target:
            await self._flush_hold()
        elif self._cushion_task is None or self._cushion_task.done():
            # Короткая реплика («да», «угу») может быть меньше запаса — не держать её дольше запаса
            self._cushion_task = asyncio.create_task(self._flush_hold_later())

    async def _flush_hold_later(self) -> None:
        try:
            await asyncio.sleep(self._hold_target / (self.line_rate * 2))
            if not self._out_streaming and self._out_hold:
                await self._flush_hold()
        except asyncio.CancelledError:
            pass

    async def _flush_hold(self) -> None:
        self._out_streaming = True
        data = bytes(self._out_hold)
        self._out_hold.clear()
        self._stream_t0 = time.time()
        self._stream_sent = len(data)
        if data:
            await self._send_bytes(data)

    def _note_inbound(self, nbytes: int) -> None:
        now = time.time()
        if not self.in_first_at:
            self.in_first_at = now
        elif self._in_last_at:
            gap = now - self._in_last_at
            if gap > self.in_gap_max:
                self.in_gap_max = gap
            if gap > INBOUND_GAP_WARN_SEC:
                self.in_gaps_long += 1
        self._in_last_at = now
        self.in_bytes += nbytes

    def _note_voice(self, pcm: bytes) -> None:
        try:
            rms = audioop.rms(pcm, 2)
        except Exception:
            return
        dur = len(pcm) / (self.line_rate * 2)
        if rms > self.in_peak_rms:
            self.in_peak_rms = rms
        if rms >= INBOUND_VOICE_RMS:
            self.in_voice_sec += dur
        elif rms == 0:
            self.in_zero_sec += dur

    def voice_summary(self) -> Optional[Tuple[str, bool]]:
        """Голос клиента во входящем звуке: сколько секунд речи, пик, сколько чистой цифровой тишины."""
        got = self.in_bytes / (self.line_rate * 2)
        if got < 1.0:
            return None
        import math
        peak = 20 * math.log10(self.in_peak_rms / 32768) if self.in_peak_rms else -99.0
        text = (f"Голос клиента во входящем звуке: речь ≈{self.in_voice_sec:.1f} с из {got:.1f} с, "
                f"пик {peak:.0f} dBFS, чистая тишина (нули) {self.in_zero_sec:.1f} с")
        bad = got >= 10.0 and self.in_voice_sec < 0.5
        gs = self.gateway_stats or {}
        if gs.get("frames_in") is not None:
            text += (f"; шлюз WhatsApp: от WhatsApp получено {int(gs.get('frames_in') or 0) * 0.02:.1f} с звука, "
                     f"вставлено тишины {int(gs.get('silence_frames') or 0) * 0.02:.1f} с, "
                     f"выброшено {int(gs.get('dropped_in') or 0) * 0.02:.1f} с")
        if bad:
            text += (" — от клиента пришла одна тишина: модель не могла его услышать. Голос теряется до сервера "
                     "(шлюз / линия), а не в модели — проверьте запись звонка и журнал шлюза")
        return text, bad

    def audio_path_summary(self) -> Optional[Tuple[str, bool]]:
        """Строка для «Логи звонка» о пути звука и признак «есть проблема» (для уровня WARN)."""
        if not self.in_first_at:
            return None
        span = max(0.0, (self._in_last_at or self.in_first_at) - self.in_first_at)
        got = self.in_bytes / (self.line_rate * 2)
        missing = max(0.0, span - got)
        text = (f"Путь звука: от клиента дошло {got:.1f} с звука за {span:.1f} с (не дошло {missing:.1f} с, "
                f"самый длинный обрыв {self.in_gap_max:.2f} с, обрывов длиннее {INBOUND_GAP_WARN_SEC:g} с: "
                f"{self.in_gaps_long}); звук клиента ждал в очереди перед моделью до {self.in_backlog_max:.2f} с; "
                f"сервер замирал до {self.loop_stall_max:.2f} с; звук агента опережал проигрывание максимум на "
                f"{self.out_ahead_max:.2f} с")
        bad = (missing > 3.0 or self.in_gap_max > 1.0 or self.out_ahead_max > 1.5
               or self.in_backlog_max > 0.5 or self.loop_stall_max > 0.4)
        return text, bad

    def _drop_stale_audio(self) -> None:
        """
        Звук клиента, накопившийся, пока хендлер подключался к модели (1,5–3 с), модели не нужен: она получила бы
        его пачкой уже после приветствия и отвечала бы на старое «алло» (звонок ab66d437: 2,86 с в очереди).
        Оставляем последние STALE_AUDIO_KEEP_SEC — начало фразы, которую клиент говорит прямо сейчас.
        """
        items = []
        while True:
            try:
                items.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        keep_audio = max(1, int(STALE_AUDIO_KEEP_SEC / self._in_batch_sec)) if self._in_batch_sec else len(items)
        audio_idx = [i for i, m in enumerate(items) if m and '"input_audio_buffer.append"' in (m.get("text") or "")]
        drop = set(audio_idx[:-keep_audio]) if len(audio_idx) > keep_audio else set()
        for i, m in enumerate(items):
            if i not in drop:
                self._queue.put_nowait(m)
        if drop:
            sec = len(drop) * self._in_batch_sec
            self.stale_dropped_sec = sec
            call_log = CallLogRecorder.current()
            if call_log is not None:
                call_log.add("sip", f"Звук линии, накопленный до подключения модели ({sec:.1f} с), не отправлен — "
                                    f"модель слышит разговор с текущего момента")

    def stall_lines(self, limit: int = 5) -> list:
        """Замирания сервера за этот звонок: «когда, сколько, какой код» — самые долгие первыми."""
        try:
            from backend.core import loop_watchdog
        except Exception:
            return []
        stalls = loop_watchdog.stalls_between(self.started_at, time.time())
        stalls.sort(key=lambda s: -s["duration"])
        out = []
        for s in stalls[:limit]:
            rel = max(0.0, s["at"] - self.started_at)
            out.append(f"Сервер замер на {s['duration']:.1f} с ({int(rel // 60):02d}:{rel % 60:04.1f} от начала звонка) — "
                       f"звук клиента в это время ждал. Код: {s['stack']}")
        if len(stalls) > limit:
            out.append(f"…и ещё замираний: {len(stalls) - limit}")
        return out

    def _stream_queued(self, now: float) -> float:
        """Оценка очереди моста, с: отдано в этом потоке минус проиграно с его начала (мост играет 1:1)."""
        return self._stream_sent / (self.line_rate * 2) - (now - self._stream_t0)

    def _on_underrun(self, now: float) -> None:
        """Очередь моста опустела посреди фразы: растим запас и добираем немного перед продолжением."""
        self.underruns += 1
        self._cushion_bytes = min(self._cushion_max,
                                  self._cushion_bytes + int(self.line_rate * 2 * OUTBOUND_CUSHION_STEP_MS / 1000))
        self._hold_target = int(self.line_rate * 2 * OUTBOUND_REBUFFER_MS / 1000)
        self._out_streaming = False
        gap = -self._stream_queued(now)
        logger.info(f"[SIP-MEDIA] call {self.call_id}: underrun #{self.underruns} ({gap:.2f}s без звука), "
                    f"запас теперь {self._cushion_bytes / (self.line_rate * 2) * 1000:.0f} мс")
        if self.underruns <= 5:
            call_log = CallLogRecorder.current()
            if call_log is not None:
                call_log.add("sip", f"Звук агента прервался посреди фразы ({gap:.2f} с, сеть): запас увеличен до "
                                    f"{self._cushion_bytes / (self.line_rate * 2) * 1000:.0f} мс")

    async def _send_bytes(self, pcm: bytes) -> None:
        if self.closed:
            return
        if pcm:
            now = time.time()
            self._play_end_est = max(now, self._play_end_est) + len(pcm) / (self.line_rate * 2)
            try:
                if audioop.rms(pcm, 2) >= OUT_VOICED_RMS:
                    self._voiced_end_est = self._play_end_est
            except Exception:
                pass
        try:
            await self.ws.send_bytes(pcm)
        except Exception:
            pass

    # ------------------------------------------------------------- hangup flow
    async def _send_hangup_mark(self) -> None:
        """Метка «трубка» мосту — после всего, что агент уже сказал (придержанное начало реплики — тоже)."""
        if self._out_hold:
            await self._flush_hold()
        self._hangup_mark_sent_at = time.time()
        await self._send_text({"type": "mark", "name": "hangup"})

    async def _hangup_after_drain(self, reason: str) -> None:
        """Дождаться, пока мост проиграет очередь звука (метка hangup), и положить трубку."""
        try:
            await self._send_hangup_mark()
            try:
                await asyncio.wait_for(self._mark_hangup.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass
            await self.hangup(reason)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning(f"[SIP-MEDIA] call {self.call_id}: drain hangup error: {exc}")
            await self.hangup(reason)

    async def _hangup_after_current_speech(self) -> None:
        """hangup_call после прощания: дождаться конца ТЕКУЩЕЙ речи агента (если он ещё говорит), проиграть очередь
        и положить трубку. Новой фразы не ждём — второе прощание не нужно."""
        try:
            if self._speech_started.is_set() and not self._speech_ended.is_set():
                try:
                    await asyncio.wait_for(self._speech_ended.wait(), timeout=HANGUP_SPEECH_END_WAIT_SEC)
                except asyncio.TimeoutError:
                    pass
            await self._send_hangup_mark()
            try:
                await asyncio.wait_for(self._mark_hangup.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass
            await self.hangup("assistant_hangup")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning(f"[SIP-MEDIA] call {self.call_id}: hangup flow error: {exc}")
            await self.hangup("assistant_hangup")

    async def _hangup_after_farewell(self) -> None:
        """Дать ассистенту договорить прощание, дождаться, пока мост его проиграет, и положить трубку."""
        try:
            try:
                await asyncio.wait_for(self._speech_started.wait(), timeout=HANGUP_FAREWELL_START_WAIT_SEC)
                try:
                    await asyncio.wait_for(self._speech_ended.wait(), timeout=40)
                except asyncio.TimeoutError:
                    pass
            except asyncio.TimeoutError:
                call_log = CallLogRecorder.current()
                if call_log is not None:
                    call_log.add("sip", f"После hangup_call агент молчал {HANGUP_FAREWELL_START_WAIT_SEC:.0f} с — "
                                        "кладём трубку без прощания")
            await self._send_hangup_mark()
            try:
                await asyncio.wait_for(self._mark_hangup.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass
            await self.hangup("assistant_hangup")
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning(f"[SIP-MEDIA] call {self.call_id}: hangup flow error: {exc}")
            await self.hangup("assistant_hangup")
