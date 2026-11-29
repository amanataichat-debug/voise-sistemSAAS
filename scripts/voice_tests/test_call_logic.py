"""Логика звонка GPT-Live: защита hangup_call, диагностика, повторы, бюджет промпта, конфиг сессии
(без сети и БД; вызовы функций и клиента подменены)."""
import asyncio
import base64
import logging
import math
import os
import struct
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.update(HOST_URL="http://x", DATABASE_URL="sqlite://", PRODUCTION="false")
logging.disable(logging.CRITICAL)

import backend.websockets.handler_live as h
import backend.websockets.live_client as lc
import backend.services.agent_voice_context as avc
from backend.websockets.call_log import CallLogRecorder

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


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


def session(phone=True, **kw):
    cl = CallLogRecorder(channel="phone" if phone else "widget")
    s = h.LiveVoiceSession(websocket=None, assistant=types.SimpleNamespace(**kw), client=FC(), db=None,
                           client_id="c", telephony=phone, call_log=cl)
    out = []

    async def em(d):
        out.append(d["type"])
    s.emit = em
    return s, out, cl


def hangup(reason="conversation_completed"):
    return {"name": "hangup_call", "call_id": "c1", "arguments": {"reason": reason, "farewell_message": "Хорошо."}}


async def hangup_guard():
    # звонок 25.10: клиент говорил 3 с назад, прощания нет → отклонить
    s, out, _ = session(); s._last_user_voice_at = time.time() - 3
    await s._on_function_call(hangup())
    check("hangup: клиент говорил 3 с назад → отклонено и модель продолжает",
          s.hangup_rejections == 1 and "function_call.started" not in out and s.client.results[0][1]["status"] == "rejected")
    s, out, _ = session(); s._last_user_voice_at = time.time() - 8
    check("hangup: клиент молчит 8 с → разрешено", s._hangup_refusal(hangup()["arguments"]) is None)
    s, out, _ = session(); s._last_user_voice_at = time.time() - 1; s._farewell_at = time.time() - 1.2
    s._caller_farewell_at = s._farewell_at
    check("hangup: клиент попрощался → разрешено", s._hangup_refusal(hangup()["arguments"]) is None)
    # 07.11.2026 (d08c06f4): агент сам сказал «до свидания» и положил трубку жалующемуся клиенту
    s, out, _ = session(); s._last_user_voice_at = time.time() - 1; s._farewell_at = time.time() - 0.5
    check("hangup: попрощался только агент, клиент говорил секунду назад → отклонено",
          s._hangup_refusal(hangup()["arguments"]) is not None)
    s, out, _ = session(); s._farewell_at = time.time() - 5; s._last_user_voice_at = time.time() - 1
    check("hangup: прощание было, но клиент заговорил снова → отклонено", s._hangup_refusal(hangup()["arguments"]) is not None)
    s, out, _ = session(); s._last_user_voice_at = time.time() - 1
    s.transcript.add("user", "Нет, спасибо, мне не интересно, не звоните больше", 0, 1)
    check("hangup: user_request и клиент правда просит закончить → разрешено",
          s._hangup_refusal(hangup("user_request")["arguments"]) is None)
    s, out, _ = session(); s._last_user_voice_at = time.time() - 1
    s.transcript.add("user", "Сен соны айтпасың, тастаймын деп айтпадың, айтпайсың", 0, 1)
    check("hangup: user_request, а клиент жалуется «ты не объясняешь» → отклонено (звонок d08c06f4)",
          s._hangup_refusal(hangup("user_request")["arguments"]) is not None)
    s, out, _ = session()
    check("hangup: клиент не говорил вовсе → разрешено", s._hangup_refusal(hangup()["arguments"]) is None)
    s, out, _ = session(phone=False); s._last_user_voice_at = time.time() - 1
    check("hangup: виджет не затронут", s._hangup_refusal(hangup()["arguments"]) is None)


async def decisions():
    ev = lambda intent, mood: {"type": "decision.event", "event": {"type": "decision.completed", "decision": {"answers": [
        {"name": "caller_intent", "choice": intent}, {"name": "caller_mood", "choice": mood}]}}}
    s, out, cl = session()
    # 22.11.2026 (a128fccf): в первых двух репликах клиента «запутался» не подсказываем — там это язык/расшифровка
    await s._on_live_event(ev("none", "confused")); await s._on_live_event(ev("none", "confused"))
    check("decisions: «запутался» в начале звонка — без подсказки", len(s.client.thinking) == 0)
    s, out, cl = session(); cl.user_turns = 2
    await s._on_live_event(ev("none", "confused"))
    check("decisions: «запутался» с первого раза — без подсказки", len(s.client.thinking) == 0)
    await s._on_live_event(ev("none", "confused"))
    check("decisions: два подряд — подсказка: не повторять сказанное, не представляться заново",
          len(s.client.thinking) == 1 and "Do not repeat" in s.client.thinking[0] and "introduce yourself again" in s.client.thinking[0])
    s, out, _ = session()
    await s._on_live_event(ev("none", "positive"))
    check("decisions: «доволен» подсказки не даёт", len(s.client.thinking) == 0)
    s, out, _ = session()
    await s._on_live_event(ev("call_back_later", "neutral"))
    check("decisions: «занят» не велит прощаться, а коротко принять договорённость без пересказа (07.11.2026)",
          "say goodbye" not in s.client.thinking[0].lower().replace("caller to say goodbye", "")
          and "confirm briefly" in s.client.thinking[0] and "without repeating" in s.client.thinking[0])
    s, out, _ = session()
    await s._on_live_event(ev("goodbye", "positive"))
    check("decisions: прощание → автозавершение ждёт тишины", s._farewell_at is not None)

    # живые эмоции на лету (владелец 27.10.2026): шутка / проблема / хорошая новость клиента
    cue = lambda c: {"type": "decision.event", "event": {"type": "decision.completed", "decision": {"answers": [
        {"name": "caller_intent", "choice": "none"}, {"name": "caller_cue", "choice": c},
        {"name": "caller_mood", "choice": "neutral"}]}}}
    s, out, cl = session()
    await s._on_live_event(cue("joke"))
    check("эмоции: клиент пошутил → подсказка посмеяться вместе", len(s.client.thinking) == 1 and "laugh along" in s.client.thinking[0])
    await s._on_live_event(cue("joke"))
    check("эмоции: вторая шутка сразу — без повторной подсказки", len(s.client.thinking) == 1)
    s._cue_hint_at["joke"] -= 35
    await s._on_live_event(cue("problem"))
    check("эмоции: проблема клиента → сочувствие, без шуток", len(s.client.thinking) == 2 and "sympathy" in s.client.thinking[1]
          and "no jokes" in s.client.thinking[1])
    check("эмоции: реакция записана в журнал звонка", any("Decisions) — подсказка живой реакции" in e["text"] for e in cl.events))
    s, out, _ = session(); s._farewell_at = time.time()
    await s._on_live_event(cue("good_news"))
    check("эмоции: после прощания подсказок нет", len(s.client.thinking) == 0)
    # звонок 27.10.2026 (f7cc4b4c): «тише/медленнее» в подсказках проседало голос, скачки тона
    # 14.11.2026 (1411-voice-lean): интонация меняется по ситуации, а голос (тембр, громкость) — один на звонок
    hints_all = " ".join(h.CUE_HINTS.values()) + " " + lc.LIVE_VOICE_HEAD + lc.LIVE_VOICE_RULES
    check("голос: нигде не просим говорить тише/медленнее (27.10.2026 — проседал до шёпота)",
          not any(w in hints_all for w in ("медленнее и тише", "говори тише", "слышимый вдох")))
    # 22.11.2026: владелец хочет живые эмоции, смех, вдох; шёпот — только пара слов (по линии 8 кГц не слышно)
    check("голос: один и тот же весь звонок, меняется интонация, без крика, шёпот — не больше пары слов",
          "Голос весь звонок один и тот же" in lc.LIVE_VOICE_HEAD and "без крика" in lc.LIVE_VOICE_HEAD
          and "шёпотом — не больше пары слов" in lc.LIVE_VOICE_HEAD
          and "СТАБИЛЬНЫЙ ГОЛОС" not in hints_all)
    check("эмоции: реакция — после того, как клиент договорит", all("When they finish" in v for v in h.CUE_HINTS.values()))
    s, out, _ = session()
    for i, c in enumerate(["joke", "problem", "good_news", "joke"]):
        s._cue_hint_at = {k: v - 100 for k, v in s._cue_hint_at.items()}
        await s._on_live_event(cue(c))
    check("эмоции: не больше 3 подсказок за звонок", len(s.client.thinking) == 3, str(len(s.client.thinking)))
    check("материалы: не говорить «уже отправил» (голос и бэкенд)",
          "«уже отправил»" in lc.LIVE_VOICE_RULES and "никогда «уже отправил»" in lc.BACKEND_SYSTEM_PROMPT)
    names = [q["name"] for q in lc.CALL_DECISION_TRIGGER["decisions"]["questions"]]
    check("эмоции: Decisions спрашивает caller_cue (joke/problem/good_news)", "caller_cue" in names)
    check("эмоции: в начале инструкций голоса — смех, сочувствие, радость, удивление по ситуации",
          all(w in lc.LIVE_VOICE_HEAD for w in ("рассмеяться", "посочувствуй", "порадуйся", "удивись", "без театра")))
    check("эмоции: подсказки Decisions без «ровного голоса» (интонация живая)",
          all("ровн" not in v for v in h.CUE_HINTS.values()) and "laugh along" in h.CUE_HINTS["joke"])
    check("подсказки Decisions на английском и без готовых фраз: язык ответа — язык разговора (звонок a128fccf)",
          all("language of the conversation" in v and "«" not in v
              for v in list(h.CUE_HINTS.values()) + list(h.MOOD_HINTS.values()) + list(h.INTENT_HINTS.values())))


async def diagnostics():
    cl = CallLogRecorder(channel="phone"); cl.latencies_ms.extend([900, 4200, 5100])
    s = h.LiveVoiceSession(websocket=None, assistant=types.SimpleNamespace(), client=FC(), db=None, client_id="c", call_log=cl)
    s.voiced_bytes = int(130 * 8000 * 2); s.function_times = [("search_knowledge_base", 3.4)] * 3
    s.repeats = {"понял": 10}; s.errors = 1; s.close_seconds = 15.0
    s._log_diagnostics(200)
    texts = " | ".join(e["text"] for e in cl.events)
    for needle, label in [("медленнее 2,5 с", "медленные ответы"), ("монолог", "монолог"), ("вызвана 3 раза", "повторные функции"),
                          ("«понял» повторено 10", "слово-паразит"), ("ошибок GPT-Live", "ошибки"), ("закрытие сессии", "закрытие")]:
        check(f"диагностика: {label}", needle in texts)
    cl2 = CallLogRecorder(channel="phone"); cl2.latencies_ms.extend([900, 1200])
    s2 = h.LiveVoiceSession(websocket=None, assistant=types.SimpleNamespace(), client=FC(), db=None, client_id="c", call_log=cl2)
    s2.voiced_bytes = int(60 * 8000 * 2); s2._log_diagnostics(200)
    check("диагностика: здоровый звонок → «замечаний нет»", any("замечаний нет" in e["text"] for e in cl2.events))

    s3, _, cl3 = session()
    for t in ["Түшүндүм.", "Ага, понял. Сейчас прикинем. Понял.", "Дайте проверю."]:
        s3._log_buf["assistant"] = t; s3._flush_log("assistant")
    check("повторы: русское и кыргызское «понял», «дайте проверю»",
          s3.repeats.get("понял") == 2 and s3.repeats.get("түшүндүм/түшүнүктүү") == 1 and s3.repeats.get("сейчас уточню/посмотрю", 0) >= 2, str(s3.repeats))


async def voiced():
    silence = base64.b64encode(b"\x00\x00" * 480).decode()
    voice = base64.b64encode(b"".join(struct.pack("<h", int(3000 * math.sin(i / 5))) for i in range(480))).decode()
    s, out, _ = session(); s.client.io_rate = 24000
    await s._on_live_event({"type": "session.output_audio.delta", "delta": silence})
    check("речь по громкости: тишина не делает агента «говорящим»", not s.assistant_speaking)
    await s._on_live_event({"type": "session.output_audio.delta", "delta": voice})
    check("речь по громкости: голос → assistant.speech.started", s.assistant_speaking and "assistant.speech.started" in out)
    s.stop_event.set(); out.clear()
    await s._on_live_event({"type": "session.output_audio.delta", "delta": voice})
    check("после остановки звонка звук игнорируется", out == [])

    # 07.11.2026 (звонок 5bf12c2d): журнал считал задержку от прихода транскрипта (≈0,8 с), а клиент ждал 2–3 с.
    # Теперь — от последнего громкого куска входящего звука, пока ассистент молчит.
    s, out, cl = session(); s.client.io_rate = 24000
    for _ in range(5):
        s._track_input_level(silence)
    s._track_input_level(voice)
    check("задержка по звуку: голос клиента над шумом линии отмечен", s._last_user_audio_at > 0)
    s._last_user_audio_at = time.time() - 2.0
    s._user_spoke_at = time.time() - 0.6
    await s._on_live_event({"type": "session.output_audio.delta", "delta": voice})
    snd = cl.latencies_ms[-1] if cl.latencies_ms else 0
    check("задержка по звуку: в журнал идёт пауза от конца речи (~2 с), а не от транскрипта (~0,6 с)",
          1900 <= snd <= 2600 and any("по звуку линии" in e["text"] for e in cl.events), str(cl.latencies_ms))
    before = s._last_user_audio_at
    s._track_input_level(voice)
    check("задержка по звуку: пока ассистент говорит, вход (эхо) не считается речью клиента",
          s._last_user_audio_at == before)
    s.assistant_speaking = False; s._user_spoke_at = time.time() - 0.5
    s._reply_started_at = time.time()
    check("задержка по звуку: звук до прошлого ответа не годится — запасной замер по транскрипту",
          s._sound_gap_ms(time.time() + 0.1) is None)

    # 07.11.2026: «шумный, перебивает, сбивается и начинает заново» — пока агент говорит, тихий звук линии
    # (эхо громкой связи, шум улицы) в модель не идёт; громкая речь клиента проходит.
    def pcm(amp, n=160):
        return base64.b64encode(b"".join(struct.pack("<h", int(amp * math.sin(i / 3))) for i in range(n))).decode()
    loud, echo = pcm(9000), pcm(500)
    import audioop as _ao

    def muted(b64):   # приглушено (≈ −24 дБ), но не цифровой ноль — без рывков «тишина ↔ шум» для модели
        r_in, r_out = _ao.rms(base64.b64decode(echo), 2), _ao.rms(base64.b64decode(b64), 2)
        return 0 < r_out <= r_in * 0.1
    g, _, gcl = session(); g.client.io_rate = 8000
    for _ in range(10):
        g._track_input_level(pcm(40)); g._gate_input(pcm(40), 0.02)   # тишина линии, агент молчит
    for _ in range(5):
        g._gate_input(loud, 0.02)                                       # клиент говорит
    check("эхо-ворота: пока агент молчит, звук идёт как есть", g._gate_input(echo, 0.02) == echo)
    g.assistant_speaking = True; g._last_audio_at = time.time(); g.echo_gate.open_until = 0.0
    check("эхо-ворота: агент говорит — тихое эхо/шум приглушаются (не в ноль)", muted(g._gate_input(echo, 0.02)))
    check("эхо-ворота: громкая речь клиента поверх агента проходит (можно перебить)", g._gate_input(loud, 0.02) == loud)
    check("эхо-ворота: хвост слова после громкого куска проходит", g._gate_input(echo, 0.02) == echo)
    g.echo_gate.open_until = 0.0; g.assistant_speaking = False; g._last_audio_at = time.time() - 0.3
    check("эхо-ворота: ещё 0,8 с после речи агента эхо приглушается", muted(g._gate_input(echo, 0.02)))
    g._last_audio_at = time.time() - 2.0
    check("эхо-ворота: потом снова всё проходит", g._gate_input(echo, 0.02) == echo)
    w, _, _ = session(phone=False); w.assistant_speaking = True; w._last_audio_at = time.time()
    check("эхо-ворота: в виджете не работают (там браузерное шумоподавление)", w._gate_input(echo, 0.02) == echo)
    q, _, _ = session(); q.client.io_rate = 8000
    for _ in range(10):
        q._track_input_level(pcm(20)); q._gate_input(pcm(20), 0.02)
    for _ in range(5):
        q._gate_input(pcm(560), 0.02)                                   # тихий клиент: речь ≈ −42 dBFS
    q.assistant_speaking = True; q._last_audio_at = time.time()
    check("эхо-ворота: тихий клиент (−42 dBFS) всё равно может перебить агента", q._gate_input(pcm(560), 0.02) == pcm(560))
    q.echo_gate.open_until = 0.0
    check("эхо-ворота: у тихого клиента эхо втрое тише его речи глушится", q._gate_input(pcm(120), 0.02) != pcm(120))
    from backend.websockets.echo_gate import LineEchoGate
    eg = LineEchoGate()
    raw = lambda amp: base64.b64decode(pcm(amp))
    for _ in range(10):
        eg.process(raw(40), False, 0.02)
    for _ in range(250):                                            # клиент говорит 5 секунд подряд
        eg.process(raw(4000), False, 0.02)
    check("эхо-ворота: долгая речь клиента не поднимает «пол» шума — его речь поверх агента проходит",
          eg.process(raw(4000), True, 0.02) == raw(4000) and (eg.floor or 0) < 100, f"floor={eg.floor}")
    eg2 = LineEchoGate()
    eg2.process(raw(9000), False, 0.02)
    check("эхо-ворота: громкое «алло» первым кадром не задирает «пол»", (eg2.floor or 0) <= 250, f"floor={eg2.floor}")
    g.echo_gate.gated_seconds = 3.0; g.reply_durations = [4.0, 18.5]; g.call_log = gcl
    g._log_diagnostics(60)
    texts = " | ".join(e["text"] for e in gcl.events)
    check("диагностика: монолог дольше 15 с и подавленный шум линии — в журнале",
          "длиннее 15 с" in texts and "шум и эхо линии" in texts, texts[-300:])


async def farewell():
    # звонок 27.10.2026 (f50d0b4e): «Да, всё, спасибо, хорошо» → «Тогда на этом всё, спасибо за звонок!»,
    # hangup_call не вызван, линия висела 35 с
    check("прощание: «Тогда на этом всё, спасибо за звонок!» — закрывающая фраза ассистента",
          h.is_assistant_closing("Тогда на этом всё, спасибо за звонок!"))
    check("прощание: «спасибо за звонок в …! Чем помочь?» — не прощание",
          not h.is_assistant_closing("Спасибо за звонок в Voksy! Чем могу помочь?"))
    check("прощание: кыргызское «Чалганыңыз үчүн рахмат, жакшы калыңыз!»",
          h.is_assistant_closing("Чалганыңыз үчүн рахмат, жакшы калыңыз!"))
    check("прощание: клиент «Да, всё, спасибо, хорошо» закончил разговор", h.is_caller_closing("Да, всё, спасибо, хорошо"))
    check("прощание: «спасибо, а сколько стоит доставка?» — не конец", not h.is_caller_closing("спасибо, а сколько стоит доставка?"))

    now = time.time()
    s, out, _ = session()
    s._last_user_voice_at = now - 12
    s._log_transcript("assistant", "Тогда на этом всё, спасибо за звонок!")
    check("автозавершение: прощание ассистента зафиксировано", s._farewell_at is not None)
    s._farewell_at = now - 6; s._last_audio_at = now - 3
    check("автозавершение: прощание + 4 с общей тишины → кладём трубку", s._should_auto_hangup(now))
    s._last_audio_at = now - 0.5
    check("автозавершение: ассистент ещё говорит → ждём", not s._should_auto_hangup(now))

    s, out, _ = session()
    s._log_transcript("assistant", "Спасибо за звонок в нашу компанию!")
    check("автозавершение: «спасибо за звонок» в приветствии (клиент ещё молчал) не считается", s._farewell_at is None)

    s, out, _ = session()
    s._last_user_voice_at = now - 1
    s._log_transcript("user", "Хорошо, спасибо")
    check("автозавершение: «хорошо, спасибо» клиента — ждём тишины", s._farewell_at is not None)
    s._log_transcript("assistant", "А вам удобно, если завтра в десять я пришлю договор?")
    check("автозавершение: ассистент продолжил разговор вопросом → прощание снято", s._farewell_at is None)


def phone_voice():
    import numpy as np
    import backend.websockets.sip_media_adapter as sma
    t = np.arange(8000) / 8000.0
    def level(freq, fx):
        x = (np.sin(2 * np.pi * freq * t) * 8000).astype(np.int16).tobytes()
        y = b"".join(fx(x[i:i + 320]) for i in range(0, len(x), 320))
        a = np.frombuffer(y, dtype=np.int16)[2000:].astype(float)
        return 20 * np.log10(np.sqrt((a ** 2).mean()) / (8000 / np.sqrt(2)))
    low, mid = level(90, sma.PhoneVoice(highpass_hz=200, gain_db=0)), level(1000, sma.PhoneVoice(highpass_hz=200, gain_db=0))
    check("звук в линию: бас 90 Гц срезан (≥ 15 дБ), 1 кГц не тронут (±1 дБ)", low <= -15 and abs(mid) <= 1.0,
          f"90 Гц {low:.1f} дБ, 1 кГц {mid:.1f} дБ")
    g = level(1000, sma.PhoneVoice(highpass_hz=0, gain_db=-3))
    check("звук в линию: усиление −3 дБ", abs(g + 3) <= 0.3, f"{g:.1f} дБ")
    full = (np.sin(2 * np.pi * 400 * t) * 32000).astype(np.int16).tobytes()
    peak = np.abs(np.frombuffer(sma.PhoneVoice(highpass_hz=0, gain_db=6)(full), dtype=np.int16)).max()
    check("звук в линию: ограничитель не даёт клиппинга при +6 дБ", peak < 32767, str(peak))
    check("звук в линию: по умолчанию включено (срез НЧ + тише)",
          sma.PhoneVoice().enabled and sma.settings.SIP_OUT_GAIN_DB < 0 and sma.settings.SIP_OUT_HIGHPASS_HZ > 0)


def voice_hints():
    check("подсказка: мужской голос cedar → мужской род", "мужском роде" in lc.voice_gender_hint("cedar"))
    check("подсказка: marin → женский род", "женском роде" in lc.voice_gender_hint("marin"))
    check("подсказка: alloy — без подсказки рода", lc.voice_gender_hint("alloy") == "")
    hint = lc.VOICE_DELEGATION_HINT
    for needle, label in [("Delegation policy", "метка делегирования OpenAI"), ("Interruption policy", "метка перебивания OpenAI"),
                          ("Backchannel policy", "метка поддакивания OpenAI"),
                          ("прощальная фраза и hangup_call", "прощание + hangup_call"),
                          ("клиент назвал время перезвона", "перезвон и материалы не делегировать"),
                          ("Шесть твёрдых правил", "шесть твёрдых правил")]:
        check(f"подсказка голосу: {label}", needle in hint)
    check("подсказка голосу: кыргызских образцов-фраз в слое платформы нет (их повторяли дословно)",
          "Чалганыңыз үчүн рахмат" not in lc.LIVE_VOICE_HEAD + hint and "Сизге кантип жардам" not in lc.LIVE_VOICE_HEAD + hint)
    check("подсказка голосу: слой платформы короткий (было ~11 тыс. символов правил, ≤ 8,5 тыс.: словарик кыргызского + пары регистра 1.1)",
          len(lc.LIVE_VOICE_HEAD) + len(hint) <= 8500, str(len(lc.LIVE_VOICE_HEAD) + len(hint)))
    check("подсказка звонка: не предлагать «созвониться» на звонке и не выдумывать «помню»",
          "созвониться" in lc.VOICE_TELEPHONY_HINT and "помню" in lc.VOICE_TELEPHONY_HINT)
    a = types.SimpleNamespace(id="x", system_prompt="Ты Анри.", functions={"enabled_functions": ["hangup_call"]},
                              voice="cedar", greeting_message=None)
    cfg = lc.OpenAILiveClient("k", a, "cid", telephony=True).build_session_config()
    check("конфиг: Backend tools и род голоса — в инструкции голосового слоя",
          "Backend tools" in cfg["instructions"] and "hangup_call" in cfg["instructions"] and "мужском роде" in cfg["instructions"])


def greeting_personal():
    from datetime import datetime
    import backend.services.sip_gateway_service as sgs
    ev, day, night = datetime(2026, 10, 27, 19, 40), datetime(2026, 10, 27, 13, 0), datetime(2026, 10, 27, 2, 0)
    p = sgs.personalize_greeting
    check("приветствие: вечер + имя", p("Здравствуйте. Чем могу помочь?", "Айбек", ev) == "Добрый вечер, Айбек. Чем могу помочь?",
          p("Здравствуйте. Чем могу помочь?", "Айбек", ev))
    check("приветствие: «Добрый день» владельца днём без имени — как было",
          p("Добрый день! Это Анри из Voksy.", "", day) == "Добрый день! Это Анри из Voksy.")
    check("приветствие: «Добрый день» вечером → «Добрый вечер»", p("Добрый день! Это Анри.", "", ev) == "Добрый вечер! Это Анри.")
    check("приветствие: ночью — «Здравствуйте»", p("Добрый вечер! Слушаю вас.", "", night).startswith("Здравствуйте!"))
    check("приветствие: имя уже во фразе — не дублируем",
          p("Здравствуйте, Айгуль! Это Анри.", "Айгуль", ev) == "Добрый вечер, Айгуль! Это Анри.")
    check("приветствие: кыргызское «Саламатсызбы» не меняем, добавляем имя",
          p("Саламатсызбы! Сизге кантип жардам берсем болот?", "Айбек", ev) == "Саламатсызбы, Айбек! Сизге кантип жардам берсем болот?")
    check("приветствие: фраза без приветствия в начале — как есть", p("Компания Voksy, слушаю вас.", "Айбек", ev) == "Компания Voksy, слушаю вас.")
    check("имя: «Клиент 0700…» и компания — не имя, «Айбек Осмонов» → «Айбек»",
          sgs.first_name("Клиент 0700123456") == "" and sgs.first_name("ООО Ромашка") == "" and sgs.first_name("Айбек Осмонов") == "Айбек")
    check("имя: ник из мессенджера («VeTeR», «AIBEK») — не имя, «Анна-Мария» и «Aibek» — имя (07.11.2026)",
          sgs.first_name("VeTeR") == "" and sgs.first_name("AIBEK") == "" and sgs.first_name("Анна-Мария") == "Анна-Мария"
          and sgs.first_name("Aibek") == "Aibek")
    check("приветствие: латинское имя произносится кириллицей (23.11.2026, «Добрый день, Nurlan!»)",
          p("Добрый день! Это Анри.", sgs.spoken_name(sgs.first_name("Nurlan Asanov")), day) == "Добрый день, Нурлан! Это Анри.")
    call = types.SimpleNamespace(direction="inbound", caller="996700000000", call_metadata={})
    check("контекст звонка: время Бишкека и время суток", "Сейчас в Бишкеке" in sgs.SipGatewayService.call_context_text(call))
    hint = lc.VOICE_DELEGATION_HINT
    head = lc.LIVE_VOICE_HEAD
    # 07.11.2026: по узкополосной линии вдохи и вздохи слышны как шум — дыхание вслух не просим
    # 07.11.2026 дыхание убрали (шум по 8 кГц); 22.11.2026 владелец вернул: лёгкий вдох и паузы — в меру
    check("подсказка голосу: живые связки, лёгкий вдох и смех — в меру, без театра",
          "живые связки" in head and "лёгкий" in head and "вдох" in head and "в меру" in head and "вздох" not in head + hint)
    check("подсказка голосу: диалог, а не монолог; каждый разговор свой, без заготовок",
          "Диалог, а не монолог" in hint and "три-четыре фразы" not in hint and "не под заготовку" in head)
    # 27.11.2026 (звонок f9b4a269): «его «да» — договори мысль» убрано — модель договаривала мысль поверх «азыр токто».
    # Теперь рецепт OpenAI «Immediate stop» для gpt-live-1.1: стоп посреди фразы, не возвращаться к брошенному ответу.
    check("подсказка голосу: перебили — замолчи сразу, даже посреди фразы (рецепт OpenAI), поддакивание — только фразу",
          "сразу замолчи" in hint and "stop speaking right away, even in the middle of a sentence" in hint
          and "Don't resume an answer they've replaced." in hint and "договори мысль" not in hint
          and "закончи фразу, но не продолжай мысль" in hint)
    # 29.11.2026: «молча слушай» гасило поддакивания (OpenAI) — частые разные короткие «ага, ооба»
    check("подсказка голосу: частые разные поддакивания (рецепт OpenAI), без «молча слушай»",
          "Use frequent short backchannels" in hint and "non-repetitive" in hint and "молча слушай" not in hint)
    check("подсказка голосу: обращение по имени к месту", "по имени к месту, не в каждой фразе" in hint)
    check("подсказка голосу: произношение CRM и латиницы", "«си-ар-эм»" in head and "«ватсап»" in head)
    # 14.11.2026: эталон владельца — демо конкурента (docs/competitor_demo_alo.md)
    check("подсказка голосу: остроумие на подколку и торг, сразу обратно к делу, что-то взамен «нет»",
          "Остроумие." in head and "возвращай разговор к делу" in head and "Вместо голого «нет»" in head)
    from backend.services.agent_prompts import VOICE_AGENT_PROMPT_BASE as _vb
    check("промпт звонка: «вы робот?» — честно и с юмором, не притворяться человеком",
          "не притворяйся человеком" in _vb and "с юмором" in _vb.replace("\n  ", " "))


async def audio_path():
    # 14.11.2026, звонок 92ea0445: диагностика пути звука в «Логи звонка»
    from backend.websockets import sip_media_adapter as sma
    sock = sma.HandlerSocket.__new__(sma.HandlerSocket)
    sock.in_bytes = 0; sock.in_first_at = 0.0; sock._in_last_at = 0.0; sock.in_gap_max = 0.0
    sock.in_gaps_long = 0; sock.out_ahead_max = 0.0; sock.in_backlog_max = 0.0; sock.loop_stall_max = 0.0
    check("путь звука: без входящего звука строки нет", sock.audio_path_summary() is None)
    t0 = time.time()
    sock.in_first_at = t0; sock._in_last_at = t0 + 10.0; sock.in_bytes = int(6.0 * 16000)
    sock.in_gap_max = 1.4; sock.in_gaps_long = 3; sock.out_ahead_max = 0.4
    text, bad = sock.audio_path_summary()
    check("путь звука: недошедший звук и обрывы видны, это проблема",
          "не дошло 4.0 с" in text and "самый длинный обрыв 1.40" in text and bad, text)
    sock.in_bytes = int(10.0 * 16000); sock.in_gap_max = 0.1; sock.in_gaps_long = 0
    check("путь звука: ровный вход — не проблема", sock.audio_path_summary()[1] is False)
    sock.in_backlog_max = 1.6
    text, bad = sock.audio_path_summary()
    check("путь звука: звук клиента копился перед моделью — видно и это проблема",
          "ждал в очереди перед моделью до 1.60 с" in text and bad, text)
    sock.in_backlog_max = 0.0; sock.loop_stall_max = 0.9
    check("путь звука: замирание сервера видно", "сервер замирал до 0.90 с" in sock.audio_path_summary()[0]
          and sock.audio_path_summary()[1])
    # 15.11.2026, звонок ab66d437: звук, накопленный до подключения модели, не уходит в модель пачкой
    import asyncio as _aio, json as _json
    sock2 = sma.HandlerSocket.__new__(sma.HandlerSocket)
    sock2._queue = _aio.Queue(); sock2._in_batch_sec = 0.02; sock2._consuming = False; sock2.stale_dropped_sec = 0.0
    for i in range(150):
        sock2._queue.put_nowait({"type": "websocket.receive",
                                 "text": _json.dumps({"type": "input_audio_buffer.append", "audio": str(i)})})
    sock2._queue.put_nowait({"type": "websocket.receive", "text": _json.dumps({"type": "ping"})})

    first = await sock2.receive()
    left = sock2._queue.qsize() + 1
    check("старт звонка: 3 с звука до подключения модели отброшены, последние 0,5 с и служебные сообщения остались",
          abs(sock2.stale_dropped_sec - 2.5) < 0.05 and left == 26 and '"125"' in first["text"],
          f"dropped={sock2.stale_dropped_sec} left={left} first={first['text'][:60]}")
    second = await sock2.receive()
    check("старт звонка: отбрасывание только один раз", sock2.stale_dropped_sec and '"126"' in second["text"])
    import re as _re
    doc = open(os.path.join(ROOT, "docs/voice_agent_prompt_anri.md"), encoding="utf-8").read()
    check("Анри: ролевую сценку играет смело, цены для примера, из роли не выходит",
          "разыграть" in doc and "из роли не выходи" in doc)
    check("подсказка голосу: не начинать каждый ответ с «понял»", "Не начинай ответы одним и тем же словом" in lc.LIVE_VOICE_RULES)
    check("подсказка голосу: не больше двух вопросов подряд — дальше решение на деталях клиента (звонок bd6e2de4)",
          "Больше двух вопросов подряд без рассказа о решении — это допрос" in lc.LIVE_VOICE_RULES)
    check("подсказка голосу: ведёт разговор сам, без тупиков после ответа",
          "Веди разговор сам, не замыкай его" in lc.LIVE_VOICE_RULES and "сделай ход дальше" in lc.LIVE_VOICE_RULES)
    check("подсказка голосу: словарик кыргызских фраз звонящих («өзүм жооп берем», «баасы канча»)",
          "«өзүм жооп берем» — отвечаю сам" in lc.LIVE_VOICE_HEAD and "«баасы" in lc.LIVE_VOICE_HEAD
          and "переспроси коротко по-кыргызски" in lc.LIVE_VOICE_HEAD)


def prompt_budget():
    blk = "# ЗНАНИЯ\n" + "В: цена? О: 5000 сом.\n" * 400
    avc.build_voice_knowledge_block = lambda db, a, budget=0: (blk[:9000], {"knowledge": 9000, "total": 9000})
    real_limit = lc.LIVE_VOICE_INSTRUCTIONS_MAX_CHARS
    check("бюджет: настроенный лимит промпта голоса не меньше 20000 (в Render не должна стоять старая "
          "переменная LIVE_VOICE_INSTRUCTIONS_MAX_CHARS)", real_limit >= 20000, f"сейчас {real_limit}")
    # Реальный случай звонка 25.10: промпт карточки 14616 + контекст 1101 при НАСТРОЕННОМ лимите
    a = types.SimpleNamespace(system_prompt="П" * 14616)
    p, st = avc.build_call_system_prompt(None, a, object(), call_context="К" * 1101, max_chars=real_limit)
    check("бюджет: звонок 25.10 (карточка 14616 + контекст 1101) при настроенном лимите — знания в промпте",
          "5000 сом" in p and st.get("total", 0) >= avc.MIN_CALL_KNOWLEDGE and not st.get("dropped"),
          f"лимит {real_limit}, знания {st.get('total', 0)}, {st}")
    for base_n, ctx_n in [(10000, 6000), (15000, 5000), (20000, 5000)]:
        a = types.SimpleNamespace(system_prompt="П" * base_n)
        p, st = avc.build_call_system_prompt(None, a, object(), call_context="К" * ctx_n, max_chars=24000)
        check(f"бюджет: карточка {base_n} + контекст {ctx_n} при лимите 24000 → знания в промпте и всё влезло",
              "5000 сом" in p and len(p) <= 24000 and not st.get("dropped"), f"len={len(p)} {st}")
    # 07.11.2026: считаем и головы инструкций (произношение + «Живой разговор»), они тоже идут голосовому слою
    total = (24000 + len(lc.LIVE_VOICE_HEAD) + len(lc.LIVE_VOICE_RULES) + len(lc.VOICE_TELEPHONY_HINT))
    check("бюджет: худший случай укладывается в 16 384 токена OpenAI (≈2,6 симв./токен, запас 5%)",
          total / 2.6 < 16384 * 0.95, f"{total} симв. ≈ {int(total / 2.6)} токенов")


def session_config():
    a = types.SimpleNamespace(id="x", system_prompt="Ты Алия.", functions={"enabled_functions": ["hangup_call"]},
                              voice="marin", greeting_message=None, live_phone_g711=True)
    opts = h.live_media_options(a)
    c = lc.OpenAILiveClient("k", a, "cid", telephony=True, greeting="  Салам!  ", **opts)
    cfg = c.build_session_config()
    check("конфиг: телефон → G.711 μ-law 8 кГц", cfg["audio"]["format"] == {"type": "audio/pcmu", "rate": 8000})
    check("конфиг: триггеры Decisions переданы", [t["event_type"] for t in cfg.get("triggers", [])] == ["session.input_transcript.delta"])
    check("конфиг: приветствие — developer-сообщение в session.input", cfg["input"][0]["role"] == "developer" and "Салам!" in cfg["input"][0]["content"][0]["text"])
    check("конфиг: параллельные функции включены", cfg["delegation"]["responses"].get("parallel_tool_calls") is True)
    w = lc.OpenAILiveClient("k", types.SimpleNamespace(**{**a.__dict__, "live_phone_g711": False}), "cid", **h.live_media_options(types.SimpleNamespace()))
    check("конфиг: виджет остаётся на PCM 24 кГц", w.build_session_config()["audio"]["format"]["rate"] == 24000)
    hint = lc.VOICE_DELEGATION_HINT
    for needle, label in [("ПОСЛЕ звонка", "правило про отправку КП после звонка"),
                          ("спрашивай то, что он уже сказал", "не переспрашивать"),
                          # 27.11.2026: итог — одной фразой, когда собрано всё для цели звонка (и сразу конец)
                          ("одной фразой подтверди итог", "итог договорённости одной фразой")]:
        check(f"подсказка голосу: {label}", needle in hint)
    cfg_i = cfg = lc.OpenAILiveClient("k", a, "cid", telephony=True).build_session_config()["instructions"]
    check("конфиг: голова (характер, язык) — в начале, правила — после промпта карточки",
          cfg_i.startswith(lc.LIVE_VOICE_HEAD) and cfg_i.index("Ты Алия.") < cfg_i.index("Шесть твёрдых правил"))


async def main():
    await hangup_guard()
    await decisions()
    await diagnostics()
    await voiced()
    await farewell()
    phone_voice()
    voice_hints()
    greeting_personal()
    await audio_path()
    prompt_budget()
    session_config()


asyncio.run(main())
print("\nПРОВАЛОВ:", failures)
