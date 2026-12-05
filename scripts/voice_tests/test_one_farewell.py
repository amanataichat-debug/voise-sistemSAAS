"""Этап 5 ТЗ голосов (docs/tz_gemini4_voices.md, 04.12.2026): одно прощание и сразу трубка — без сети и БД.

Жалобы владельца: (а) агент попрощался и долго не клал трубку; (б) прощался дважды («…жакшы калыңыз» — и ещё раз).
Причина: после hangup_call SIP-адаптер ждал НОВОЕ начало речи агента до 8 с; у Gemini функции BLOCKING, и после
ответа функции модель начинала новую реплику — прощалась второй раз или молчала (8 с тишины).

Проверяем:
- счёт прощаний агента по тексту реплики (FarewellTrack, farewell_count);
- ответ hangup_call: «уже попрощался — молчи» / «одно короткое прощание» по решению кода;
- сессия Gemini Live: уже попрощался → call.hangup с drain сразу (до события функции адаптеру), не попрощался →
  трубка, как только одна фраза прощания доиграла, молчит — трубка без неё; взаимное прощание → трубка без
  второго прощания; строка «Прощаний агента за звонок»;
- GPT-Live: прощание считается, hangup_call получает farewell_said, взаимное прощание кладёт трубку;
- SIP-адаптер: трубку ведёт сессия (hangup_by_session) — своего ожидания нет; после прощания — без ожидания новой
  фразы; звук после метки «трубка» в линию не идёт; call.hangup перебивает ожидание фразы; строка
  «агент договорил → трубка через N с».
"""
import os
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import asyncio, base64, json, sys, time, types

sys.path.insert(0, ROOT)
os.environ.update(HOST_URL="https://example.com", DATABASE_URL="sqlite://", PRODUCTION="false", OPENAI_API_KEY="k")

from backend.core.config import settings  # noqa: F401
from backend.functions.hangup_call import HangupCallFunction
from backend.websockets import handler_gemini_live as gl
from backend.websockets import handler_live as h
from backend.websockets import sip_media_adapter as sma
from backend.websockets.call_guard import CallEndGuard
from backend.websockets.call_log import CallLogRecorder
from backend.websockets.gemini_client import GeminiLiveClient
from backend.websockets.sip_media_adapter import HandlerSocket

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 20))


def texts(cl):
    return [e["text"] for e in cl.events]


# ---------- счёт прощаний ----------
check("одна прощальная фраза из двух прощальных слов — одно прощание",
      h.farewell_count("До свидания, всего доброго!") == 1 and h.farewell_count("Спасибо за звонок, хорошего дня!") == 1)
_double = ("Спасибо, я вам напишу в WhatsApp, жакшы калыңыз. Спасибо, я вам напишу в WhatsApp, жакшы калыңыз.")
check("повтор прощания через несколько слов — два прощания (жалоба владельца)", h.farewell_count(_double) == 2)
ft = h.FarewellTrack()
ft.on_assistant("Хорошо, я отправлю вам в WhatsApp.", False)
check("реплика без прощания — не считается", ft.count == 0 and ft.at is None)
ft.on_assistant("Хорошо, я отправлю вам в WhatsApp. До свидания!", True)
check("прощание в конце реплики — одно", ft.count == 1 and ft.at is not None)
ft.on_assistant("Хорошо, я отправлю вам в WhatsApp. До свидания! Всего", True)
check("фрагменты той же фразы прощания не считаются вторым прощанием", ft.count == 1)
ft.on_assistant("Хорошо, я отправлю вам в WhatsApp. До свидания! А, ещё вопрос: вам удобно завтра?", False)
check("агент продолжил разговор после прощания — прощания сейчас нет (но было одно)", ft.at is None and ft.count == 1)
ft.new_segment()
ft.on_assistant("Жакшы калыңыз!", True)
check("новая реплика с прощанием — второе прощание", ft.count == 2)
now = time.time()
ft2 = h.FarewellTrack()
ft2.on_assistant("До свидания!", True, now=now - 2)
check("said: прощание после последней речи клиента — да; клиент заговорил позже — нет",
      ft2.said(now - 5, now) and not ft2.said(now - 0.5, now))
check("said: прощание старше 30 с — не считается", not ft2.said(now - 60, now + 40))
check("взаимное прощание: агент → клиент → 0,6 с тишины",
      h.mutual_farewell_ready(now - 3, now - 1, now - 1, now)
      and not h.mutual_farewell_ready(now - 3, now - 1, now - 0.2, now)    # клиент ещё говорит
      and not h.mutual_farewell_ready(None, now - 1, now - 1, now)          # агент не прощался
      and not h.mutual_farewell_ready(now - 1, now - 3, now - 3, now))      # клиент прощался раньше агента

# ---------- ответ hangup_call ----------
r_said = run(HangupCallFunction.execute({"reason": "conversation_completed"}, {"farewell_said": True}))
r_not = run(HangupCallFunction.execute({"reason": "conversation_completed"}, {"farewell_said": False}))
r_old = run(HangupCallFunction.execute({"reason": "conversation_completed"}, {}))
check("hangup_call: уже попрощался → «ничего больше не говори», без просьбы попрощаться",
      "уже попрощался" in r_said["message"] and "НИЧЕГО" in r_said["message"] and "Скажи" not in r_said["message"])
check("hangup_call: не попрощался → одно короткое прощание",
      "ОДНО короткое прощание" in r_not["message"] and "уже попрощался" not in r_not["message"])
check("hangup_call: виджет / без решения кода — прежний текст", "Если в этом ответе ты ещё НЕ попрощался" in r_old["message"])
check("hangup_call: везде — молчать после, не переходить на английский",
      all("английский" in r["message"] for r in (r_said, r_not, r_old)))


# ---------- сессия Gemini Live ----------
class RawWS:
    """Адаптер для сессии: всё, что сессия шлёт напрямую и через _ObserveSocket."""
    def __init__(self):
        self.sent = []

    async def send_json(self, d, mode="text"):
        self.sent.append(d)

    def types(self):
        return [d.get("type") for d in self.sent]


class FakeGoogleWS:
    async def send(self, data): pass
    async def close(self): pass


def gemini_session():
    cl = CallLogRecorder(channel="phone")
    asst = types.SimpleNamespace(id="a", line_wideband=False)
    client = GeminiLiveClient("k", types.SimpleNamespace(id="a", functions=None, system_prompt="p", voice=None),
                              "c", await_setup=True)
    client.is_connected = True
    client.ws = FakeGoogleWS()
    raw = RawWS()
    sess = gl.GeminiLiveVoiceSession(raw, asst, client, None, "c", True, cl)
    sess._greet_generated, sess._greet_first_audio, sess._greet_audio_s = True, 0.0, 0.0   # приветствие прошло
    return sess, gl._ObserveSocket(raw, sess), raw, client, cl


AUDIO = base64.b64encode(b"\x00\x10" * 2400).decode()   # 100 мс 24 кГц
HANGUP_STARTED = {"type": "function_call.started", "function": "hangup_call", "function_call_id": "h1"}
HANGUP_EXEC = {"type": "function_call.executing", "function": "hangup_call", "function_call_id": "h1",
               "arguments": {"reason": "conversation_completed"}}


async def gemini_said_case():
    sess, obs, raw, client, cl = gemini_session()
    await obs.send_json({"type": "transcript.delta", "role": "user", "delta": "Рахмат, баары түшүнүктүү"})
    await asyncio.sleep(0.05)
    await obs.send_json({"type": "response.audio.delta", "delta": AUDIO})
    await obs.send_json({"type": "transcript.delta", "role": "assistant",
                         "delta": "Макул, WhatsAppка жазып коём. Жакшы калыңыз!"})
    await obs.send_json(dict(HANGUP_STARTED))
    t0 = time.time()
    await obs.send_json(dict(HANGUP_EXEC))
    took = time.time() - t0
    result = await HangupCallFunction.execute({"reason": "conversation_completed"},
                                              {"farewell_said": client.farewell_said})
    await asyncio.sleep(0.05)
    return sess, raw, client, cl, took, result


sess, raw, client, cl, took, result = run(gemini_said_case())
ty = raw.types()
check("Gemini: цикл чтения сообщений Google не ждёт решения (событие функции проходит сразу)", took < 0.05,
      round(took, 3))
check("Gemini: агент уже попрощался → call.hangup с drain сразу",
      "call.hangup" in ty and raw.sent[ty.index("call.hangup")].get("drain") is True, ty)
_ex = [d for d in raw.sent if d.get("type") == "function_call.executing"][0]
_st = [d for d in raw.sent if d.get("type") == "function_call.started"][0]
check("Gemini: адаптер получает hangup_by_session (своего ожидания 8 с не запускает)",
      _st.get("hangup_by_session") and _ex.get("hangup_by_session"))
check("Gemini: ответ функции ждёт решения сессии → «уже попрощался, ничего не говори»",
      client.farewell_said.done() and client.farewell_said.result() is True and "уже попрощался" in result["message"])
check("Gemini: журнал — «агент уже попрощался — трубка, как только прощание доиграет»",
      any("уже попрощался" in t for t in texts(cl)))
check("Gemini: доигрывание прощания больше не перебивается (hangup в процессе)", sess._hangup_in_progress)


async def gemini_not_said_case(speak: bool):
    sess, obs, raw, client, cl = gemini_session()
    await obs.send_json({"type": "transcript.delta", "role": "user", "delta": "Жарайт, жазып коюңуз"})
    await asyncio.sleep(0.05)
    await obs.send_json({"type": "response.audio.delta", "delta": AUDIO})
    await obs.send_json({"type": "transcript.delta", "role": "assistant", "delta": "Макул, азыр WhatsAppка жиберем."})
    await obs.send_json(dict(HANGUP_STARTED))
    t0 = time.time()
    await obs.send_json(dict(HANGUP_EXEC))
    result = await HangupCallFunction.execute({"reason": "conversation_completed"},
                                              {"farewell_said": client.farewell_said})
    settle = time.time() - t0
    client.farewell_said = client.farewell_said.result()
    before = list(raw.types())
    if speak:
        await asyncio.sleep(0.2)
        await obs.send_json({"type": "response.audio.delta", "delta": AUDIO})
        await obs.send_json({"type": "transcript.delta", "role": "assistant", "delta": " Жакшы калыңыз!"})
        await asyncio.sleep(0.05)
        await obs.send_json({"type": "assistant.speech.ended"})
        await asyncio.sleep(0.3)
    else:
        await asyncio.sleep(gl.FAREWELL_START_WAIT_SEC + 0.3)
    after = list(raw.types())
    return sess, raw, client, cl, settle, before, after, result


gl_wait = gl.FAREWELL_START_WAIT_SEC
gl.FAREWELL_START_WAIT_SEC = 0.6
sess, raw, client, cl, settle, before, after, result = run(gemini_not_said_case(True))
check("Gemini: не попрощался → решение после того, как текст догнал звук (≤ 0,6 с), трубку сразу не кладём",
      settle < 0.7 and "call.hangup" not in before and client.farewell_said is False
      and "ОДНО короткое прощание" in result["message"], (round(settle, 2), before))
check("Gemini: одна фраза прощания доиграла (turnComplete) → call.hangup с drain",
      "call.hangup" in after and [d for d in raw.sent if d.get("type") == "call.hangup"][0].get("drain") is True, after)
check("Gemini: прощание одно — счётчик 1", sess.guard.farewells.count == 1, sess.guard.farewells.count)
sess, raw, client, cl, settle, before, after, result = run(gemini_not_said_case(False))
check("Gemini: после hangup_call агент молчит → трубка без прощания через FAREWELL_START_WAIT_SEC, строка в журнале",
      "call.hangup" in after and any("кладём трубку без прощания" in t for t in texts(cl)), after)
gl.FAREWELL_START_WAIT_SEC = gl_wait


async def gemini_finish_line():
    sess, obs, raw, client, cl = gemini_session()
    await obs.send_json({"type": "transcript.delta", "role": "user", "delta": "Ок"})
    await asyncio.sleep(0.02)
    await obs.send_json({"type": "transcript.delta", "role": "assistant", "delta": _double})
    client.census = {}
    client.reconnect_count = 0
    client.go_away_seen = 0
    sess._send_webhook = lambda: asyncio.sleep(0)
    await sess._finish("test")
    return sess, cl


sess, cl = run(gemini_finish_line())
check("Gemini: двойное прощание — строка-предупреждение и итог «Прощаний агента за звонок: 2 — должно быть одно»",
      sess.guard.farewells.count == 2 and any("Агент попрощался ещё раз" in t for t in texts(cl))
      and any("Прощаний агента за звонок: 2" in t for t in texts(cl)), texts(cl)[-3:])

# взаимное прощание (страж)
g = CallEndGuard(True, CallLogRecorder(channel="phone"))
g.on_transcript("user", "Жарайт, болду")
g.on_transcript("assistant", "Макул, жакшы калыңыз!")
g.on_transcript("user", "Рахмат, сизге да жакшы калыңыз")
check("страж: агент попрощался, клиент ответил прощанием — ещё говорит → рано", not g.should_auto_hangup(time.time()))
check("страж: клиент замолчал 0,6 с → трубка сразу, без второго прощания агента",
      g.should_auto_hangup(time.time() + 0.7) and g.auto_reason == "mutual")
g.mark_hangup_sent("прощание и тишина")
check("страж: журнал — «клиент ответил прощанием — кладём трубку»",
      any("клиент ответил прощанием" in e["text"] for e in g.call_log.events))
g2 = CallEndGuard(True, None)
g2.on_transcript("assistant", "Спасибо за звонок в нашу компанию!")
check("страж: «спасибо за звонок» до первой речи клиента (приветствие) — не прощание", g2.farewells.count == 0)


# ---------- GPT-Live ----------
class FC:
    session_id = "s"
    io_rate = 8000
    enabled_functions = ["hangup_call"]

    def __init__(self):
        self.results, self.thinking = [], []

    async def send_function_result(self, cid, res):
        self.results.append((cid, res))
        return {"success": True}

    async def append_thinking(self, text):
        self.thinking.append(text)
        return True

    def decode_output_b64(self, x):
        return x


def live_session():
    cl = CallLogRecorder(channel="phone")
    s = h.LiveVoiceSession(websocket=None, assistant=types.SimpleNamespace(), client=FC(), db=None,
                           client_id="c", telephony=True, call_log=cl)
    out = []

    async def em(d):
        out.append(d)
    s.emit = em
    return s, out, cl


async def live_case(farewell: bool):
    s, out, cl = live_session()
    ctx = {}

    async def fake_exec(**kw):
        ctx.update(kw.get("context") or {})
    orig = h.execute_and_send_function_result
    h.execute_and_send_function_result = fake_exec
    try:
        s._log_transcript("user", "Хорошо, спасибо, всё понятно")
        s._flush_log("user")
        s._last_user_voice_at = time.time() - 7    # клиент давно молчит — защита hangup_call пропускает
        s._log_transcript("assistant", "Отлично, отправлю в WhatsApp. До свидания!" if farewell
                          else "Отлично, отправлю в WhatsApp.")
        await s._on_function_call({"name": "hangup_call", "call_id": "c1",
                                   "arguments": {"reason": "conversation_completed"}})
        await asyncio.sleep(0.05)
    finally:
        h.execute_and_send_function_result = orig
    return s, out, cl, ctx


s, out, cl, ctx = run(live_case(True))
ex = [d for d in out if d.get("type") == "function_call.executing"]
check("GPT-Live: агент попрощался → hangup_call с farewell_said=True (адаптер новой фразы не ждёт)",
      ex and ex[0].get("farewell_said") is True and ctx.get("farewell_said") is True, (ex, ctx.get("farewell_said")))
check("GPT-Live: прощание посчитано один раз", s.farewells.count == 1)
s, out, cl, ctx = run(live_case(False))
ex = [d for d in out if d.get("type") == "function_call.executing"]
check("GPT-Live: не попрощался → farewell_said=False (одно короткое прощание)",
      ex and ex[0].get("farewell_said") is False and ctx.get("farewell_said") is False)

s, out, cl = live_session()
s._last_user_voice_at = time.time()
s._log_transcript("user", "Жарайт, болду")
s._flush_log("user")
s._log_transcript("assistant", "Макул, жакшы калыңыз!")
s._flush_log("assistant")
time.sleep(0.02)
s._last_user_voice_at = time.time()
s._log_transcript("user", "Рахмат, сизге да жакшы калыңыз")
check("GPT-Live: взаимное прощание — пока клиент говорит, трубку не кладём", not s._should_auto_hangup(time.time()))
s._last_audio_at = time.time()   # агент ещё доигрывает звук — при взаимном прощании это не мешает (drain)
check("GPT-Live: клиент замолчал 0,6 с → трубка без второго прощания",
      s._should_auto_hangup(time.time() + 0.7))
run(s._auto_hangup())
check("GPT-Live: взаимное прощание — call.hangup с drain и строка в журнале",
      out and out[-1].get("type") == "call.hangup" and out[-1].get("drain") is True
      and any("клиент ответил прощанием" in t for t in texts(cl)))


# ---------- SIP-адаптер ----------
class BridgeWS:
    def __init__(self):
        self.texts, self.bytes = [], 0
        self._q = asyncio.Queue()

    async def send_text(self, t): self.texts.append(json.loads(t))
    async def send_bytes(self, b): self.bytes += len(b)
    async def receive(self): return await self._q.get()
    async def close(self): pass

    def kinds(self):
        return [m.get("type") for m in self.texts]


import math, struct
LOUD = base64.b64encode(b"".join(struct.pack("<h", int(9000 * math.sin(2 * math.pi * 440 * i / 24000)))
                                 for i in range(2400))).decode()    # тон 440 Гц, 100 мс 24 кГц (речь)


async def adapter_session_driven():
    cl = CallLogRecorder(channel="phone")
    token = cl.activate()
    ws = BridgeWS()
    hs = HandlerSocket(ws, "gemini", "c1")
    hs.start()
    await hs.send_json({"type": "response.audio.delta", "delta": LOUD})
    await hs.send_json(dict(HANGUP_STARTED, hangup_by_session=True))
    await hs.send_json(dict(HANGUP_EXEC, hangup_by_session=True, farewell_said=True))
    no_task = hs._hangup_task is None
    await hs.send_json({"type": "call.hangup", "reason": "farewell_said", "drain": True})
    await asyncio.sleep(0.05)
    sent_before = ws.bytes
    for _ in range(3):   # второе прощание после метки (0,3 с)
        await hs.send_json({"type": "response.audio.delta", "delta": LOUD})
    dropped = ws.bytes == sent_before and hs.after_mark_dropped_sec > 0
    await ws._q.put({"text": json.dumps({"type": "mark", "name": "hangup"})})
    await asyncio.sleep(0.2)
    kinds = ws.kinds()
    await hs.finish()
    from backend.websockets.call_log import CURRENT_CALL_LOG
    CURRENT_CALL_LOG.reset(token)
    return no_task, dropped, kinds, cl


no_task, dropped, kinds, cl = run(adapter_session_driven())
check("адаптер: hangup_by_session — своего ожидания прощания не запускает", no_task)
check("адаптер: call.hangup drain → метка, после неё звук модели в линию не идёт", dropped)
check("адаптер: мост доиграл → трубка", kinds[:2] == ["mark", "hangup"], kinds)
check("адаптер: в журнале «агент договорил → трубка через N с» и сколько звука не пропущено",
      any(t.startswith("Конец звонка: агент договорил → трубка через") and "не пропущено" in t for t in texts(cl)),
      texts(cl))


async def adapter_after_current_speech():
    ws = BridgeWS()
    hs = HandlerSocket(ws, "openai", "c2")
    hs.start()
    await hs.send_json({"type": "assistant.speech.started"})
    await hs.send_json({"type": "response.audio.delta", "delta": LOUD})
    await hs.send_json(dict(HANGUP_EXEC, farewell_said=True))
    await asyncio.sleep(0.1)
    early = ws.kinds()
    t0 = time.time()
    await hs.send_json({"type": "assistant.speech.ended"})
    await asyncio.sleep(0.1)
    after_end = ws.kinds()
    await ws._q.put({"text": json.dumps({"type": "mark", "name": "hangup"})})
    await asyncio.sleep(0.2)
    done = ws.kinds()
    await hs.finish()
    return early, after_end, done, time.time() - t0, hs.bytes_per_second


early, after_end, done, took, _bps = run(adapter_after_current_speech())
check("адаптер (GPT-Live): уже попрощался, агент ещё договаривает — метку не шлём", "mark" not in early, early)
check("адаптер (GPT-Live): договорил → сразу метка (новую фразу не ждём, придержанный звук отдан до метки)",
      after_end and after_end[0] == "mark", after_end)
check("адаптер (GPT-Live): мост доиграл → трубка", done[:2] == ["mark", "hangup"], done)


async def adapter_silent_after_hangup():
    cl = CallLogRecorder(channel="phone")
    token = cl.activate()
    ws = BridgeWS()
    hs = HandlerSocket(ws, "gemini", "c3")
    hs.start()
    t0 = time.time()
    await hs.send_json(dict(HANGUP_EXEC))     # без решения сессии: прежний путь, ждём фразу прощания
    while "mark" not in ws.kinds() and time.time() - t0 < 3:
        await asyncio.sleep(0.05)
    took = time.time() - t0
    await hs.finish()
    from backend.websockets.call_log import CURRENT_CALL_LOG
    CURRENT_CALL_LOG.reset(token)
    return took, cl


_wait = sma.HANGUP_FAREWELL_START_WAIT_SEC
sma.HANGUP_FAREWELL_START_WAIT_SEC = 0.4
took, cl = run(adapter_silent_after_hangup())
sma.HANGUP_FAREWELL_START_WAIT_SEC = _wait
check("адаптер: прежний путь — агент молчит после hangup_call → метка через HANGUP_FAREWELL_START_WAIT_SEC, строка",
      0.35 <= took < 1.0 and any("агент молчал" in t for t in texts(cl)), round(took, 2))
check("адаптер: ожидание фразы прощания короче прежних 8 с", sma.HANGUP_FAREWELL_START_WAIT_SEC <= 5.0)


async def adapter_override():
    ws = BridgeWS()
    hs = HandlerSocket(ws, "gemini", "c4")
    hs.start()
    await hs.send_json(dict(HANGUP_EXEC))                 # ждём фразу прощания (до 5 с)
    await asyncio.sleep(0.1)
    await hs.send_json({"type": "call.hangup", "reason": "farewell", "drain": True})   # хендлер знает лучше
    await asyncio.sleep(0.1)
    kinds = ws.kinds()
    await hs.finish()
    return kinds


kinds = run(adapter_override())
check("адаптер: call.hangup перебивает ожидание новой фразы — метка сразу", kinds[:1] == ["mark"], kinds)


# ---------- сквозной путь: настоящий разбор сообщений Google → hangup_call → ответ функции ----------
from backend.websockets import handler_gemini


class ScriptedGoogleWS:
    """Сервер Gemini: заготовленные события по очереди, запоминает отправленное (toolResponse)."""
    def __init__(self, events):
        self.events = [json.dumps(e) for e in events]
        self.sent = []

    async def send(self, data):
        self.sent.append(json.loads(data))

    async def recv(self):
        if self.events:
            await asyncio.sleep(0.01)
            return self.events.pop(0)
        await asyncio.sleep(3600)

    async def close(self):
        pass


def _turn(text, role):
    key = "inputTranscription" if role == "user" else "outputTranscription"
    return {"serverContent": {key: {"text": text}}}


async def e2e_case(agent_text):
    sess, obs, raw, client, cl = gemini_session()
    client.assistant_config.greeting_message = None
    client.enabled_functions = ["hangup_call"]
    client.blocking_tools = True
    async def _saver(*a, **k):
        return None
    client.turn_saver = _saver    # карточка: стенограмма потоком transcript.delta
    audio = {"serverContent": {"modelTurn": {"parts": [{"inlineData": {"mimeType": "audio/pcm;rate=24000",
                                                                       "data": AUDIO}}]}}}
    client.ws = ScriptedGoogleWS([
        _turn("Рахмат, сизге да жакшы калыңыз", "user"),
        audio,
        _turn(agent_text, "assistant"),
        {"toolCall": {"functionCalls": [{"id": "h1", "name": "hangup_call",
                                         "args": {"reason": "conversation_completed"}}]}},
    ])
    state = {"is_user_speaking": False, "is_assistant_speaking": False, "last_speech_start": 0,
             "last_speech_stop": 0, "interruption_count": 0, "last_interruption_time": 0}
    task = asyncio.create_task(handler_gemini.handle_gemini_messages(client, obs, state))
    for _ in range(80):
        await asyncio.sleep(0.05)
        if any("toolResponse" in m for m in client.ws.sent):
            break
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    if sess._hangup_task:
        sess._hangup_task.cancel()
        await asyncio.gather(sess._hangup_task, return_exceptions=True)
    resp = [m for m in client.ws.sent if "toolResponse" in m]
    return raw, resp


raw, resp = run(e2e_case("Макул, WhatsAppка жазып коём. Жакшы калыңыз!"))
_r = json.dumps(resp, ensure_ascii=False)
check("сквозной путь: агент попрощался → Google получает ответ hangup_call «уже попрощался, ничего не говори»",
      len(resp) == 1 and "уже попрощался" in _r and "Скажи ОДНО" not in _r, _r[:300])
check("сквозной путь: трубка — call.hangup с drain, без ожидания новой фразы",
      "call.hangup" in raw.types() and [d for d in raw.sent if d.get("type") == "call.hangup"][0].get("drain") is True,
      raw.types())
raw, resp = run(e2e_case("Макул, WhatsAppка жазып коём."))
_r = json.dumps(resp, ensure_ascii=False)
check("сквозной путь: агент не прощался → Google получает «скажи ОДНО короткое прощание», трубка ещё не положена",
      len(resp) == 1 and "ОДНО короткое прощание" in _r and "call.hangup" not in raw.types(), (_r[:200], raw.types()))

print(f"\nПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
