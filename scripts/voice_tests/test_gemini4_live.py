"""Gemini 4 Live (`gemini-4-live`, 03.12.2026) у движка Voksy Live Go — без сети и БД.

Что проверяем (справочник: docs/gemini_live_4_reference.md):
- модель по умолчанию у карточек / помощника владельца — gemini-4-live, у старых Gemini-ассистентов — 3.8;
- рассуждения по умолчанию выключены (функции BLOCKING), GEMINI_4_THINKING_LEVEL включает их (NON_BLOCKING, без scheduling);
- язык и акцент голоса speechConfig.languageCode — по фразе приветствия (ky / ru), выключатель и свой код;
- отказы Google: язык голоса → повтор без него; голос / модель → сразу gemini-3.8-live с классическим голосом того же
  рода; новая модель не открылась на ключе → следующие звонки воркера сразу на 3.8; посреди разговора — без этого;
- телефон оператора уходит в 4 Live звуком 8 кГц (телефонный детектор речи), WhatsApp и 3.8 — 16 кГц;
- голоса библиотеки (реестр services/gemini_voices.py): регистр, подписи, род, список кабинета.
"""
import os
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import asyncio, base64, contextlib, io, json, sys, types

sys.path.insert(0, ROOT)
os.environ.update(HOST_URL="https://example.com", DATABASE_URL="sqlite://", PRODUCTION="false", OPENAI_API_KEY="k")
for _k in ("GEMINI_LIVE_MODEL", "GEMINI_4_THINKING_LEVEL", "GEMINI_SPEECH_LANGUAGE", "GEMINI_PHONE_8K",
           "GEMINI_INPUT_TRANSCRIPTION_LANGUAGES"):
    os.environ.pop(_k, None)

import websockets as _ws
from websockets.frames import Close

from backend.core.config import settings  # noqa: F401
from backend.services import gemini_voices as gv
from backend.websockets import gemini_client as gc_mod
from backend.websockets import handler_gemini_live as gl
from backend.websockets.gemini_client import GeminiLiveClient

failures = 0
def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1

def run(coro):
    return asyncio.run(asyncio.wait_for(coro, 10))


# ---------- поддельный Google: отказ на setup по условию или setupComplete ----------
class RecWS:
    def __init__(self, reject, reason):
        self.sent, self.reject, self.reason, self._answered = [], reject, reason, False
    async def send(self, data): self.sent.append(json.loads(data))
    async def close(self): pass
    async def recv(self):
        setup = [m for m in self.sent if "setup" in m][-1]["setup"]
        if not self._answered and self.reject(setup):
            raise _ws.exceptions.ConnectionClosedError(Close(1007, self.reason(setup)), None)
        if self._answered:
            await asyncio.sleep(3600)
        self._answered = True
        return json.dumps({"setupComplete": {}})


def card(reject=lambda s: False, reason=lambda s: "Request contains an invalid argument.", voice="Aoede",
         greeting="Саламатсызбы! Сизге кантип жардам берсем болот?", language="ky", key="key-1", functions=None,
         await_setup=True, clear_down=True):
    if clear_down:
        gc_mod._MODEL_DOWN.clear()
    sockets = []
    async def fake_connect(*a, **kw):
        sockets.append(RecWS(reject, reason)); return sockets[-1]
    asst = types.SimpleNamespace(id="a1", user_id=None, name="T", greeting_message=greeting, google_sheet_id=None,
                                 functions=functions, voice=None, system_prompt="Ты администратор салона.",
                                 live_voice=voice.lower(), language=language)
    c = GeminiLiveClient(key, asst, "c", db_session=None, voice_override=voice, record_conversation=False,
                         realtime_text=True, await_setup=await_setup, voice_hints=True, telephony=True,
                         blocking_tools=True)
    from backend.websockets.voice_hints import greeting_language
    c.speech_language = greeting_language(greeting, language)
    return c, sockets, fake_connect


def connect(c, fake_connect, method="connect"):
    orig = gc_mod.websockets.connect
    gc_mod.websockets.connect = fake_connect
    try:
        return run(getattr(c, method)())
    finally:
        gc_mod.websockets.connect = orig


def setups(sockets):
    return [[m for m in s.sent if "setup" in m][-1]["setup"] for s in sockets]


FUNCS = [{"name": "search_knowledge_base", "description": "Поиск", "parameters": {"type": "object", "properties": {}}}]

# ---------- модель и рассуждения ----------
check("модель по умолчанию — gemini-4-live", gc_mod.GEMINI_LIVE_MODEL == "gemini-4-live", gc_mod.GEMINI_LIVE_MODEL)
check("запасная модель — gemini-3.8-live", gc_mod.STABLE_LIVE_MODEL == "gemini-3.8-live")
check("is_gemini4: 4 Live да, перевод и 3.8 — нет",
      gc_mod.is_gemini4("gemini-4-live") and gc_mod.is_gemini4("models/gemini-4-live")
      and not gc_mod.is_gemini4("gemini-4-live-translate") and not gc_mod.is_gemini4("gemini-3.8-live"))
check("4 Live: рассуждения по умолчанию выключены (самый быстрый ответ)", gc_mod.thinking_level("gemini-4-live") is None)
os.environ["GEMINI_4_THINKING_LEVEL"] = "medium"
check("GEMINI_4_THINKING_LEVEL=medium → MEDIUM", gc_mod.thinking_level("gemini-4-live") == "MEDIUM")
os.environ["GEMINI_4_THINKING_LEVEL"] = "minimal"
check("GEMINI_4_THINKING_LEVEL=minimal → поле не шлём", gc_mod.thinking_level("gemini-4-live") is None)
os.environ.pop("GEMINI_4_THINKING_LEVEL")
check("3.8 extended-thinking по-прежнему LOW, 3.8 — нет",
      gc_mod.thinking_level("gemini-3.8-live-extended-thinking") == "LOW" and gc_mod.thinking_level("gemini-3.8-live") is None)

c, socks, fc = card(functions=FUNCS)
ok = connect(c, fc)
st = setups(socks)[-1]
decl = [d for t in st.get("tools", []) for d in t.get("function_declarations", [])]
check("карточка: сессия открылась на gemini-4-live одной попыткой",
      ok is True and len(socks) == 1 and st["model"] == "models/gemini-4-live", (ok, len(socks), st.get("model")))
check("4 Live: без thinkingConfig, функции BLOCKING",
      "thinkingConfig" not in st["generationConfig"] and decl and all(d["behavior"] == "BLOCKING" for d in decl), decl)
check("4 Live: язык и акцент голоса ky по кыргызскому приветствию",
      st["generationConfig"]["speechConfig"].get("languageCode") == "ky" and c.sent_speech_language == "ky",
      st["generationConfig"]["speechConfig"])
check("4 Live: голос — prebuiltVoiceConfig.voiceName, как у 3.8",
      st["generationConfig"]["speechConfig"]["voiceConfig"] == {"prebuiltVoiceConfig": {"voiceName": "Aoede"}})
check("4 Live: долгие звонки и подсказка языков текста как раньше",
      "sessionResumption" in st and st["inputAudioTranscription"] == {"languageCodes": ["ru", "ky"]})
check("4 Live: affective dialog и proactivity не шлём", "ffective" not in json.dumps(st) and "proactiv" not in json.dumps(st))

c, socks, fc = card(greeting="Здравствуйте! Чем могу помочь?", language="ky")
connect(c, fc)
check("русское приветствие на кыргызской карточке → голос ru",
      setups(socks)[-1]["generationConfig"]["speechConfig"].get("languageCode") == "ru")
c, socks, fc = card(greeting="", language="ky")
c.assistant_config.greeting_message = None
connect(c, fc)
check("без приветствия — язык карточки (ky)", setups(socks)[-1]["generationConfig"]["speechConfig"].get("languageCode") == "ky")

os.environ["GEMINI_SPEECH_LANGUAGE"] = "none"
c, socks, fc = card()
connect(c, fc)
check("GEMINI_SPEECH_LANGUAGE=none → languageCode не шлём",
      "languageCode" not in setups(socks)[-1]["generationConfig"]["speechConfig"])
os.environ["GEMINI_SPEECH_LANGUAGE"] = "ru-RU"
c, socks, fc = card()
connect(c, fc)
check("GEMINI_SPEECH_LANGUAGE=ru-RU → свой код для всех",
      setups(socks)[-1]["generationConfig"]["speechConfig"].get("languageCode") == "ru-RU")
os.environ.pop("GEMINI_SPEECH_LANGUAGE")

c, socks, fc = card(await_setup=False)
check("старый Gemini-ассистент (без ожидания setup и отката) остаётся на 3.8", c.model == "gemini-3.8-live")
connect(c, fc)
check("старый Gemini-ассистент: languageCode не шлём",
      "languageCode" not in setups(socks)[-1]["generationConfig"]["speechConfig"])

# 3.8 (откат): поле языка голоса не шлём — как было до 4 Live
c, socks, fc = card()
c.model = "gemini-3.8-live"
connect(c, fc)
check("gemini-3.8-live: languageCode не шлём (проверенный setup)",
      "languageCode" not in setups(socks)[-1]["generationConfig"]["speechConfig"])

# рассуждения 4 Live: функции NON_BLOCKING, в ответе функции нет scheduling
os.environ["GEMINI_4_THINKING_LEVEL"] = "low"
c, socks, fc = card(functions=FUNCS)
connect(c, fc)
st = setups(socks)[-1]
decl = [d for t in st.get("tools", []) for d in t.get("function_declarations", [])]
check("4 Live с рассуждениями: thinkingConfig LOW, функции NON_BLOCKING",
      st["generationConfig"].get("thinkingConfig") == {"thinkingLevel": "LOW"}
      and decl and all(d["behavior"] == "NON_BLOCKING" for d in decl), (st["generationConfig"], decl))
c.register_function_call("id1", "search_knowledge_base")
run(c.send_function_result("id1", {"ok": True}))
fr = [m for m in c.ws.sent if "toolResponse" in m][0]["toolResponse"]["functionResponses"][0]
check("4 Live с рассуждениями: scheduling в toolResponse не шлём (иначе ошибка Google)", "scheduling" not in fr, fr)
os.environ.pop("GEMINI_4_THINKING_LEVEL")

# ---------- отказы Google ----------
check("отказ про язык голоса распознаётся, про языки текста — нет",
      gc_mod.about_speech_language("Invalid value at 'setup.generation_config.speech_config.language_code' (ky)")
      and gc_mod.about_speech_language("Unsupported language: ky")
      and not gc_mod.about_speech_language("Invalid inputAudioTranscription.languageCodes")
      and not gc_mod.about_speech_language("Request contains an invalid argument."))

c, socks, fc = card(reject=lambda s: "languageCode" in s["generationConfig"]["speechConfig"],
                    reason=lambda s: "Invalid value at 'setup.generation_config.speech_config.language_code'")
ok = connect(c, fc)
st = setups(socks)[-1]
check("язык голоса не принят → повтор на 4 Live без него, долгие звонки остаются",
      ok is True and len(socks) == 2 and st["model"] == "models/gemini-4-live"
      and "languageCode" not in st["generationConfig"]["speechConfig"] and "sessionResumption" in st,
      (ok, len(socks), st.get("model")))

c, socks, fc = card(reject=lambda s: s["model"].endswith("gemini-4-live") and "languageCode" in s["generationConfig"]["speechConfig"])
ok = connect(c, fc)
st = setups(socks)[-1]
check("непонятный отказ на 4 Live → одна попытка без языка голоса, разговор на 4 Live с возобновлением",
      ok is True and len(socks) == 2 and st["model"] == "models/gemini-4-live" and "sessionResumption" in st,
      (ok, len(socks)))

# голос библиотеки не принят → 3.8 и классический голос того же рода
gv.set_cache([{"name": "Bakyt", "title": "Бакыт", "gender": "m", "language_code": "ky", "accent": "", "description": ""},
              {"name": "Aizada", "title": "", "gender": "f", "language_code": "ky", "accent": "Bishkek",
               "description": "warm"}])
c, socks, fc = card(voice="Bakyt", reject=lambda s: s["model"].endswith("gemini-4-live"),
                    reason=lambda s: "Voice 'Bakyt' is not available")
ok = connect(c, fc)
st = setups(socks)[-1]
check("голос не принят 4 Live → сразу gemini-3.8-live (без урезания setup на 4 Live)",
      ok is True and len(socks) == 2 and st["model"] == "models/gemini-3.8-live", (ok, len(socks)))
check("на 3.8 голос библиотеки заменён классическим того же рода (муж. → Orus)",
      st["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"] == "Orus"
      and c.voice_used == "Orus", c.voice_used)
check("отказ голоса не помечает модель недоступной на ключе", not gc_mod._MODEL_DOWN)

# модель не открылась → сразу 3.8; следующий звонок воркера на этом ключе — сразу 3.8, другой ключ — снова 4 Live
c, socks, fc = card(reject=lambda s: s["model"].endswith("gemini-4-live"),
                    reason=lambda s: "models/gemini-4-live is not found for API version v1beta")
ok = connect(c, fc)
check("модели нет на ключе → сразу gemini-3.8-live, одна лишняя попытка",
      ok is True and len(socks) == 2 and setups(socks)[-1]["model"] == "models/gemini-3.8-live", (ok, len(socks)))
c, socks, fc = card(reject=lambda s: s["model"].endswith("gemini-4-live"), clear_down=False)
ok = connect(c, fc)
check("следующий звонок на том же ключе — сразу 3.8, без попытки на 4 Live",
      ok is True and len(socks) == 1 and setups(socks)[0]["model"] == "models/gemini-3.8-live", (ok, len(socks)))
c, socks, fc = card(key="key-2", clear_down=False)
ok = connect(c, fc)
check("другой ключ — снова gemini-4-live", ok is True and setups(socks)[0]["model"] == "models/gemini-4-live")
c, socks, fc = card(key="key-1", clear_down=False)
c.resume_handle, c.greeting_sent = "H1", True
ok = connect(c, fc, "reconnect")
check("переподключение посреди разговора на 4 Live не уходит на 3.8 из-за чужого отказа",
      ok is True and setups(socks)[0]["model"] == "models/gemini-4-live"
      and setups(socks)[0].get("sessionResumption") == {"handle": "H1"}, setups(socks)[0].get("model"))
gc_mod._MODEL_DOWN.clear()

# ---------- звук: телефон 8 кГц на 4 Live ----------
class _SentWS:
    def __init__(self): self.sent = []
    async def send_json(self, d, mode="text"): self.sent.append(d)

def phone_session(model, wideband=False, telephony=True):
    asst = types.SimpleNamespace(id="a", line_wideband=wideband)
    client = GeminiLiveClient("k", types.SimpleNamespace(id="a", functions=None, system_prompt="p", voice=None),
                              "c", await_setup=True)
    client.model = model
    client.is_connected = True
    client.ws = RecWS(lambda s: False, lambda s: "")
    sess = gl.GeminiLiveVoiceSession(_SentWS(), asst, client, None, "c", telephony, None)
    sess._greet_generated, sess._greet_first_audio, sess._greet_audio_s = True, 0.0, 0.0   # приветствие уже прошло
    return sess, client

pcm16 = b"\x10\x00" * 1600   # 100 мс при 16 кГц
for model, wide, tel, env, want_rate, name in [
        ("gemini-4-live", False, True, None, 8000, "оператор на 4 Live → 8 кГц (телефонный детектор речи)"),
        ("gemini-4-live", True, True, None, 16000, "WhatsApp (широкая полоса) на 4 Live → 16 кГц"),
        ("gemini-3.8-live", False, True, None, 16000, "оператор на 3.8 (откат) → 16 кГц, как было"),
        ("gemini-4-live", False, False, None, 16000, "виджет на 4 Live → 16 кГц"),
        ("gemini-4-live", False, True, "0", 16000, "GEMINI_PHONE_8K=0 → 16 кГц")]:
    if env is None:
        os.environ.pop("GEMINI_PHONE_8K", None)
    else:
        os.environ["GEMINI_PHONE_8K"] = env
    sess, client = phone_session(model, wide, tel)
    run(sess._feed(pcm16))
    audio = [m["realtimeInput"]["audio"] for m in client.ws.sent if "realtimeInput" in m]
    n = len(base64.b64decode(audio[0]["data"])) if audio else 0
    # 1600 отсчётов: у телефона это 100 мс при 16 кГц, у виджета — при 24 кГц (сжимается до 16)
    want_n = 1600 * want_rate // (16000 if tel else 24000)
    check(name, audio and audio[0]["mimeType"] == f"audio/pcm;rate={want_rate}" and abs(n - want_n * 2) <= 8,
          (audio[0]["mimeType"] if audio else None, n))
os.environ.pop("GEMINI_PHONE_8K", None)

# ---------- голоса библиотеки ----------
check("реестр: регистр имени восстанавливается (bakyt → Bakyt, kore → Kore)",
      gv.resolve("bakyt") == "Bakyt" and gv.resolve("KORE") == "Kore" and gv.resolve("nobody") is None)
check("реестр: голоса библиотеки первыми, классические — все 30",
      gv.all_voices()[:2] == ["Bakyt", "Aizada"] and len(gv.all_voices()) == 32 and gv.library_names() == ["Bakyt", "Aizada"])
lab = gv.labels()
check("подписи: библиотека — пол и язык, классические — как раньше",
      lab["Bakyt"].startswith("муж., кыргызский") and "кыргызский" in lab["Aizada"] and lab["Kore"].startswith("жен."), lab["Bakyt"])
check("род голоса: библиотека и классика", gv.gender("aizada") == "f" and gv.gender("Bakyt") == "m" and gv.gender("Puck") == "m")
check("классический вместо голоса библиотеки: жен. → Aoede, классический остаётся собой",
      gv.classic_for("Aizada") == "Aoede" and gv.classic_for("kore") == "Kore")
check("хендлер карточки понимает голос библиотеки", gl.resolve_voice("aizada") == "Aizada" and gl.resolve_voice("zzz") == "Aoede")
from backend.websockets.voice_hints import gemini_prompt_tail
check("промпт: род агента по голосу библиотеки (жен.)", "женский" in gemini_prompt_tail("Aizada"))
from backend.api import agent as agent_api
check("агент: голос библиотеки сохраняется для движка gemini_live, чужой — нет",
      agent_api._live_voice_for_engine("gemini_live", "Aizada") == "aizada"
      and agent_api._live_voice_for_engine("gemini_live", "marin") is None)
raw = {"id": "Bakyt", "displayName": "Bakyt", "languageCode": "ky", "regionCode": "KG", "gender": "MALE",
       "accent": "Bishkek", "description": "calm", "type": "PREBUILT"}
nv = gv.normalize_library_voice(raw)
check("ответ Google voices.list (camelCase) читается",
      nv["name"] == "Bakyt" and nv["language_code"] == "ky" and nv["gender"] == "m" and nv["region_code"] == "KG", nv)
check("язык голоса: ky, ru, en-US; без карточки — ru",
      gv.speech_language_code("ky") == "ky" and gv.speech_language_code("ru-RU") == "ru"
      and gv.speech_language_code("en") == "en-US" and gv.speech_language_code(None) == "ru")
gv.set_cache([])

# ---------- голоса библиотеки по умолчанию (посев при старте) ----------
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from backend.models.gemini_voice import GeminiLibraryVoice
_eng = create_engine("sqlite://")
GeminiLibraryVoice.__table__.create(_eng)
_db = sessionmaker(bind=_eng)()
_n1 = gv.seed_library(_db)
_names = sorted(n for (n,) in _db.query(GeminiLibraryVoice.voice_name).all())
check("посев: открыты 4 голоса библиотеки",
      _n1 == 4 and _names == sorted(v["voice_name"] for v in gv.SEED_LIBRARY_VOICES), (_n1, _names))
check("посев: у голосов род и язык (жен./муж., ru-RU / tr-TR)",
      {r.voice_name: r.gender for r in _db.query(GeminiLibraryVoice)} == {
          "ru-ru-podcaster-1": "f", "ru-ru-concierge-1": "m", "tr-tr-tutor-1": "f", "tr-tr-storyteller-1": "m"})
check("посев повторно — без дублей", gv.seed_library(_db) == 0 and _db.query(GeminiLibraryVoice).count() == 4)
_r = _db.query(GeminiLibraryVoice).filter_by(voice_name="tr-tr-tutor-1").one()
_r.active = False
_db.commit()
check("посев не включает голос, выключенный владельцем (--disable)",
      gv.seed_library(_db) == 0 and _db.query(GeminiLibraryVoice).filter_by(voice_name="tr-tr-tutor-1").one().active is False)
_db.close()
gv.set_cache([{"name": v["voice_name"], "title": v["title"], "gender": v["gender"],
               "language_code": v["language_code"], "accent": "", "description": ""} for v in gv.SEED_LIBRARY_VOICES])
check("кабинет: голоса по умолчанию в списке, регистр имени как у Google",
      gv.all_voices()[:4] == [v["voice_name"] for v in gv.SEED_LIBRARY_VOICES]
      and gv.resolve("RU-RU-PODCASTER-1") == "ru-ru-podcaster-1")
check("род для промпта и отката: подкастер — жен. (→ Aoede), консьерж — муж. (→ Orus)",
      gv.gender("ru-ru-podcaster-1") == "f" and gv.classic_for("ru-ru-podcaster-1") == "Aoede"
      and gv.classic_for("ru-ru-concierge-1") == "Orus")
check("хендлер карточки понимает голос по умолчанию", gl.resolve_voice("tr-tr-storyteller-1") == "tr-tr-storyteller-1")
check("агент: голос по умолчанию сохраняется для движка gemini_live",
      agent_api._live_voice_for_engine("gemini_live", "ru-ru-concierge-1") == "ru-ru-concierge-1")
gv.set_cache([])

# ---------- правило кыргызской речи по-кыргызски ----------
from backend.websockets import voice_hints as vh
os.environ.pop("GEMINI_KY_SPEECH_RULE", None)
_ky = vh.gemini_prompt_head("Aoede", "ky", "Саламатсызбы! Сизге кантип жардам берем?")
check("кыргызская линия: правило речи по-кыргызски в начале промпта",
      vh.KYRGYZ_SPEECH_RULE_KY in _ky and "ө, ү, ң, ы" in vh.KYRGYZ_SPEECH_RULE_KY and _ky.count(vh.KYRGYZ_SPEECH_RULE_KY) == 1)
check("правило по-кыргызски идёт после правила понимания (KYRGYZ_LINE_NOTE)",
      _ky.index(vh.KYRGYZ_LINE_NOTE) < _ky.index(vh.KYRGYZ_SPEECH_RULE_KY))
_ky_ru = vh.gemini_prompt_head("Aoede", "ky", "Здравствуйте! Чем помочь?")
check("кыргызская карточка с русским приветствием — правило тоже есть, один раз",
      _ky_ru.count(vh.KYRGYZ_SPEECH_RULE_KY) == 1)
check("русская линия — без правила", vh.KYRGYZ_SPEECH_RULE_KY not in vh.gemini_prompt_head("Aoede", "ru", "Здравствуйте!"))
os.environ["GEMINI_KY_SPEECH_RULE"] = "ru"
_off = vh.gemini_prompt_head("Aoede", "ky", "Саламатсызбы!")
check("GEMINI_KY_SPEECH_RULE=ru — правила нет, правило понимания остаётся",
      vh.KYRGYZ_SPEECH_RULE_KY not in _off and vh.KYRGYZ_LINE_NOTE in _off)
os.environ.pop("GEMINI_KY_SPEECH_RULE", None)

# сессия карточки: признак для журнала звонка
c, socks, fake = card(greeting="Саламатсызбы! Кандай жардам керек?")
c.language = "ky"   # язык карточки хендлер передаёт в конструктор (language=)
ok = connect(c, fake)
check("сессия кыргызской карточки отмечает правило (строка «Сессия начата» в журнале)",
      ok is True and c.ky_speech_rule is True
      and vh.KYRGYZ_SPEECH_RULE_KY in setups(socks)[0]["systemInstruction"]["parts"][0]["text"])
c, socks, fake = card(greeting="Здравствуйте! Чем помочь?", language="ru")
c.language = "ru"
connect(c, fake)
check("русская карточка — без правила", c.ky_speech_rule is False)

# ---------- характер голоса (стиль общения) ----------
from backend.services import voice_styles as vs
check("характеры: юмор, ирония, логичный, серьёзный, позитивный, тёплый … — у всех подпись, описание и фразы ky/ru",
      {"humor", "irony", "logic", "serious", "positive", "warm", "energetic", "calm", "charming", "friendly"} <= set(vs.keys())
      and all(st["title"] and st["hint"] and st["sample"].get("ky") and st["sample"].get("ru") and st["words"]
              for st in vs.STYLES.values()))
_all_hints = " ".join(st["hint"] for st in vs.STYLES.values()).lower()
check("характеры — слой платформы: без компаний и брендов",
      not any(w in _all_hints for w in ("voksy", "вокси", "анри", "салон", "окна")))
check("характеры: описание поведения без готовых реплик в кавычках",
      not any("«" in st["hint"] for st in vs.STYLES.values()))
check("кыргызские фразы кастинга — с кыргызскими буквами",
      all(any(ch in st["sample"]["ky"] for ch in "өүң") for st in vs.STYLES.values()))
_ib = vs.prompt_block("irony")
check("ирония и юмор: при недовольном клиенте — без шуток и иронии; инструкция владельца главнее",
      "без шуток и иронии" in _ib and "главнее" in _ib and "никогда не насмехаешься" in _ib)
gv.set_cache([{"name": "tr-tr-witty-1", "title": "", "gender": "f", "language_code": "tr-TR", "accent": "",
               "description": "", "style": "humor"},
              {"name": "Sulafat", "title": "", "gender": "f", "language_code": "", "accent": "", "description": "",
               "style": "warm"},
              {"name": "ru-ru-plain-1", "title": "", "gender": "m", "language_code": "ru-RU", "accent": "",
               "description": "", "style": ""}])
check("реестр: характер голоса библиотеки и классического (строка с именем Sulafat)",
      gv.style_of("TR-TR-WITTY-1") == "humor" and gv.style_of("sulafat") == "warm" and gv.style_of("ru-ru-plain-1") == ""
      and gv.style_of("Kore") == "")
check("классический голос со строкой характера не дублируется в списке кабинета",
      gv.all_voices().count("Sulafat") == 1 and gv.library_names() == ["tr-tr-witty-1", "ru-ru-plain-1"])
_lab = gv.labels()
check("подпись: характер первым («С юмором · жен., турецкий»), у классического тоже",
      _lab["tr-tr-witty-1"].startswith("С юмором · жен., турецкий") and _lab["Sulafat"].startswith("Тёплый, заботливый · жен.")
      and _lab["Kore"] == gv.GEMINI_LIVE_VOICE_LABELS["Kore"], (_lab["tr-tr-witty-1"], _lab["Sulafat"]))
_h = vh.gemini_prompt_head("tr-tr-witty-1", "ru", "Здравствуйте!")
check("промпт звонка: характер голоса сразу после общего «ХАРАКТЕР», один раз",
      vs.STYLES["humor"]["hint"] in _h and _h.index("- ХАРАКТЕР.") < _h.index("Характер твоего голоса: с юмором")
      and _h.count("Характер твоего голоса") == 1)
check("голос без характера — промпт как раньше", "Характер твоего голоса" not in vh.gemini_prompt_head("Kore", "ru", "Здравствуйте!")
      and "Характер твоего голоса" not in vh.gemini_prompt_head("ru-ru-plain-1", "ru", "Здравствуйте!"))
check("неизвестный ключ характера — пусто", vs.prompt_block("nope") == "" and vs.title(None) == "")
gv.set_cache([])

# ---------- кастинг голосов (scripts/gemini_voices.py --casting) ----------
import importlib.util
_spec = importlib.util.spec_from_file_location("gemini_voices_script", os.path.join(ROOT, "scripts", "gemini_voices.py"))
gvs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gvs)
_orig_lookup = gvs._lookup
check("роли кастинга: этап 1 и 2 (12 ролей), у каждой есть характер из справочника",
      {"female-velvet", "female-tender", "male-calm", "female-sales", "female-young", "female-warm", "female-mature", "male-deep",
       "male-announcer", "male-young", "male-sales", "male-senior"} <= set(gvs.ROLES)
      and all(vs.get(r["style"]) for r in gvs.ROLES.values()))
# 04.12.2026, владелец: «мужские голоса как стариковские, много думают» — молодой парень без возраста и медленной подачи
_yg = gvs.pick_candidates([{"name": "ru-ru-guy-1", "gender": "m", "language_code": "ru-RU", "pitch": "medium",
                            "description": "young, quick and witty"},
                           {"name": "ru-ru-old-2", "gender": "m", "language_code": "ru-RU",
                            "description": "gravelly, seasoned, slow"},
                           {"name": "ru-ru-low-1", "gender": "m", "language_code": "ru-RU", "pitch": "low"},
                           {"name": "ru-ru-plain-1", "gender": "m", "language_code": "ru-RU"}],
                          gvs.ROLES["male-young"], "humor", ["ru"], [], 5)
check("кастинг «молодой парень»: быстрый и остроумный — первым, «стариковский» и низкий — мимо",
      [v["name"] for v in _yg] == ["ru-ru-guy-1", "ru-ru-plain-1"], [(v["name"], v["why"]) for v in _yg])
# 04.12.2026, Render: «22-year-old Concierge…» — «old» из возраста считалось «пожилой», из 981 голоса мимо ушло 943
_real = [
    {"name": "de-de-podcaster-3", "gender": "m", "language_code": "de-DE", "pitch": "medium",
     "persona": "Video Voiceover & Host / Training Voiceover (Trivia Host)", "context": "Content & Media",
     "description": "29-year-old Trivia Host from Germany. Speaks German. Voice is energetic, colorful, and fast"},
    {"name": "ko-kr-commercial-4", "gender": "m", "language_code": "ko-KR", "pitch": "medium",
     "persona": "Advertising Pitch & Commerce / Commercial Voiceover (Influencer)", "context": "Growth & Marketing",
     "description": "29-year-old Influencer from Busan, South Korea. Voice is clear, medium-pitch, and friendly"},
    {"name": "ar-001-advisor-10", "gender": "m", "language_code": "ar-001", "pitch": "medium",
     "persona": "High-Trust Advisor / Authoritative Advisor (Lawyer)", "context": "Enterprise Agent",
     "description": "50-year-old Lawyer from the Arab World. Tone is professional yet approachable"},
    {"name": "en-us-grandpa-1", "gender": "m", "language_code": "en-US", "pitch": "low",
     "description": "An old man, gravelly and slow"},
]
_rs = {}
_rp = {v["name"]: v for v in gvs.pick_candidates(_real, gvs.ROLES["male-young"], "humor", [], [], 10, stats=_rs,
                                                trust_gender=True)}
check("кастинг: «N-year-old» в описании Google — не «пожилой»; молодой и быстрый проходит с очками",
      "de-de-podcaster-3" in _rp and not any(w.startswith("−old") for w in _rp["de-de-podcaster-3"]["why"])
      and _rp["de-de-podcaster-3"]["score"] >= 5, _rp.get("de-de-podcaster-3"))
check("кастинг: продажи из персоны Google («Commerce», «Commercial», «Influencer») — плюс молодому продавцу",
      "ko-kr-commercial-4" in _rp and "commercial" in _rp["ko-kr-commercial-4"]["why"], _rp.get("ko-kr-commercial-4"))
check("кастинг: «старый, хрипит, медленно» и «юрист 50 лет, авторитетный» — мимо молодого парня",
      "en-us-grandpa-1" not in _rp and "ar-001-advisor-10" not in _rp and _rs["negative"] == 2, (list(_rp), _rs))
# 04.12.2026, владелец: «девушки 18–25, максимум до 25; в основном быстрые, медленных 2–3; пару голосов как в аниме»
check("возраст: «Late 20s» = 28, «early 20s» = 22, «20s» = 25",
      gvs.voice_age("Late 20s Smart-home voice assistant") == 28 and gvs.voice_age("in her early 20s") == 22
      and gvs.voice_age("a woman in her 20s") == 25 and gvs.voice_age("23-year-old Influencer") == 23)
_girls = [
    {"name": "tr-tr-commercial-2", "gender": "f", "language_code": "tr-TR", "pitch": "medium",
     "persona": "Advertising Pitch & Commerce / Commercial Voiceover (Influencer)", "context": "Growth & Marketing",
     "description": "22-year-old Influencer from Istanbul. Voice is bright, fast, and eager."},
    {"name": "ru-ru-assistant-4", "gender": "f", "language_code": "ru-RU", "pitch": "medium",
     "description": "Late 20s assistant from Moscow. Voice is warm and fast."},
    {"name": "en-us-host-9", "gender": "f", "language_code": "en-US", "pitch": "medium",
     "description": "33-year-old Host. Voice is energetic and fast."},
    {"name": "en-us-calm-2", "gender": "f", "language_code": "en-US", "pitch": "medium",
     "description": "24-year-old Student. Voice is slow and unhurried."},
    {"name": "pl-pl-assistant-1", "gender": "f", "language_code": "pl-PL"},
]
_gs = {}
_gp = [v["name"] for v in gvs.pick_candidates(_girls, gvs.ROLES["female-sales-young"], "energetic",
                                              ["tr", "ru", "en", "pl"], [], 10, stats=_gs, trust_gender=True)]
check("кастинг «девушка 18–25»: 22 года и быстрая — да; 28 и 33 года — мимо совсем; медленная — мимо; без возраста — остаётся",
      _gp == ["tr-tr-commercial-2", "pl-pl-assistant-1"] and _gs.get("too_old") == 2, (_gp, _gs))
_old_ok = gvs.pick_candidates([{"name": "en-us-velvet-3", "gender": "f", "language_code": "en-US",
                                "description": "31-year-old Narrator. Voice is velvety and smooth."}],
                              gvs.ROLES["female-velvet"], "charming", ["en"], [], 5, trust_gender=True)
_cap = {**gvs.ROLES["female-velvet"], "age": (18, 25), "age_strict": True}
_old_cut = gvs.pick_candidates([{"name": "en-us-velvet-3", "gender": "f", "language_code": "en-US",
                                 "description": "31-year-old Narrator. Voice is velvety and smooth."}],
                               _cap, "charming", ["en"], [], 5, trust_gender=True)
check("--age-max 25: бархатная 31 года проходит в обычном кастинге и отсекается с пределом", len(_old_ok) == 1 and not _old_cut)
_an = [v["name"] for v in gvs.pick_candidates(
    [{"name": "ja-jp-idol-1", "gender": "f", "language_code": "ja-JP", "pitch": "high",
      "description": "19-year-old Idol from Tokyo. Voice is cute, bubbly and playful."},
     {"name": "ja-jp-narrator-2", "gender": "f", "language_code": "ja-JP", "pitch": "low",
      "description": "45-year-old Narrator. Voice is deep and calm."}],
    gvs.ROLES["female-anime"], "positive", ["ja"], [], 5, trust_gender=True)]
check("кастинг «аниме»: звонкая 19-летняя — да, 45-летняя с низким голосом — нет", _an == ["ja-jp-idol-1"], _an)
check("классические кандидаты ролей существуют и нужного пола",
      all(gv.is_classic(n) and gv.gender(n) == r["gender"] for r in gvs.ROLES.values() for n in r.get("classics", ())))
check("возраст из описания Google", gvs.voice_age("Female, around 32 years old, warm") == 32
      and gvs.voice_age("in her 30s") == 35 and gvs.voice_age("a man in his sixties") == 65
      and gvs.voice_age("около 45 лет") == 45 and gvs.voice_age("warm and smooth") is None)
check("язык и персона диктора из имени голоса",
      gvs.voice_lang({"name": "az-az-concierge-2"}) == "az" and gvs.voice_lang({"name": "x", "language_code": "tr-TR"}) == "tr"
      and gvs.voice_persona({"name": "tr-tr-storyteller-1"}) == "storyteller")
_lib = [
    {"name": "ru-ru-velvet-1", "gender": "f", "language_code": "ru-RU", "description": "Female, 27 years old, velvet, sultry, confident"},
    {"name": "ru-ru-news-1", "gender": "f", "language_code": "ru-RU", "description": "Female, 30 years old, newsreader, formal, smooth"},
    {"name": "ru-ru-shrill-1", "gender": "f", "language_code": "ru-RU", "description": "Young, shrill, high-pitched", "pitch": "high"},
    {"name": "ru-ru-warm-2", "gender": "f", "language_code": "ru-RU", "description": "Female, 25 years old, warm, smooth"},
    {"name": "ru-ru-warm-3", "gender": "f", "language_code": "ru-RU", "description": "warm, young"},
    {"name": "tr-tr-husky-1", "gender": "f", "language_code": "tr-TR", "description": "Female, 29, husky, smooth, warm"},
    {"name": "az-az-silky-1", "gender": "f", "language_code": "az-AZ", "description": "silky, charming, young"},
    {"name": "az-az-man-1", "gender": "m", "language_code": "az-AZ", "description": "velvet, deep"},
    {"name": "ru-ru-podcaster-1", "gender": "f", "language_code": "ru-RU", "description": "warm, engaging, young"},
    {"name": "en-us-velvet-1", "gender": "f", "language_code": "en-US", "description": "velvet, sultry, young"},
    {"name": "kk-kz-soft-1", "gender": "f", "language_code": "kk-KZ", "region_code": "KZ", "description": "soft, warm, young"},
    {"name": "Kore", "gender": "f", "language_code": "", "description": "confident"},
]
_role = gvs.ROLES["female-velvet"]
_pick = gvs.pick_candidates(_lib, _role, "charming", ["ru", "tr", "az"], ["KZ"], 6,
                            {n.lower() for n in _role["exclude"]})
_names = [v["name"] for v in _pick]
check("кастинг: только нужный пол и языки (ru/tr/az + регион KZ), без классических, без отвергнутых владельцем",
      "az-az-man-1" not in _names and "en-us-velvet-1" not in _names and "Kore" not in _names
      and "ru-ru-podcaster-1" not in _names and "kk-kz-soft-1" in _names, _names)
check("кастинг: «пронзительный, высокий» и диктор новостей не проходят или ниже бархатного",
      "ru-ru-shrill-1" not in _names and _names.index("ru-ru-velvet-1") < (_names.index("ru-ru-news-1") if "ru-ru-news-1" in _names else 99), _names)
check("кастинг: языки по очереди (лучший русский, турецкий, азербайджанский, казахский регион, потом вторые)",
      _names[:4] == ["ru-ru-velvet-1", "tr-tr-husky-1", "az-az-silky-1", "kk-kz-soft-1"] and len(_names) == 6, _names)
_male = gvs.pick_candidates([{"name": "az-az-concierge-1", "gender": "m", "language_code": "az-AZ", "description": "polite"},
                             {"name": "az-az-host-1", "gender": "m", "language_code": "az-AZ", "description": "polite"}],
                            gvs.ROLES["male-calm"], "calm", ["az"], [], 5)
check("кастинг мужской: персона как у понравившегося concierge — выше", [v["name"] for v in _male][0] == "az-az-concierge-1"
      and "как concierge" in _male[0]["why"], [v.get("why") for v in _male])

# 04.12.2026, Render: из 1096 женских голосов в кандидаты не попал ни один — описаний в списке Google почти нет,
# а отбор требовал очков > 0. Голос без описания остаётся кандидатом (ниже подходящих по словам).
_nv = gv.normalize_library_voice({"id": "ru-ru-host-3", "languageCode": "ru-RU", "gender": "female",
                                  "persona": "Warm, Friendly", "context": "Conversational", "pitch": "low"})
check("voices.list: поле context читается", _nv["context"] == "Conversational" and _nv["persona"] == "Warm, Friendly", _nv)
_bare = [{"name": f"ru-ru-host-{i}", "gender": "f", "language_code": "ru-RU"} for i in range(1, 6)] + \
        [{"name": "tr-tr-host-1", "gender": "f", "language_code": "tr-TR"},
         {"name": "ru-ru-velvet-9", "gender": "f", "language_code": "ru-RU", "description": "velvet, young"},
         {"name": "ru-ru-old-1", "gender": "f", "language_code": "ru-RU", "description": "elderly, stern"},
         {"name": "en-us-host-1", "gender": "f", "language_code": "en-US"},
         {"name": "ru-ru-man-1", "gender": "m", "language_code": "ru-RU"},
         {"name": "ru-ru-nogender-1", "gender": "", "language_code": "ru-RU"}]
_st = {}
_bp = gvs.pick_candidates(_bare, _role, "charming", ["ru", "tr"], [], 6, stats=_st, trust_gender=True)
_bn = [v["name"] for v in _bp]
check("кастинг: голоса без описания проходят (0 очков), с подходящими словами — первыми, с нежелательными — нет",
      len(_bn) == 6 and _bn[0] == "ru-ru-velvet-9" and "tr-tr-host-1" in _bn and "ru-ru-old-1" not in _bn
      and "ru-ru-man-1" not in _bn and "en-us-host-1" not in _bn, _bn)
check("кастинг: воронка отбора для --dry (пол, язык, описание, отсеяно, кандидаты)",
      _st["total"] == len(_bare) and _st["wrong_gender"] == 1 and _st["wrong_lang"] == 1 and _st["lang_ok"] == 9
      and _st["with_text"] == 2 and _st["negative"] == 1 and _st["kept"] == 8 and _st["samples"]
      and _st["langs_seen"].get("en") == 1, _st)
_bp2 = gvs.pick_candidates(_bare, _role, "charming", ["ru"], [], 20, trust_gender=False)
check("кастинг: без фильтра пола у Google пустой пол — мимо (может быть мужской голос)",
      "ru-ru-nogender-1" not in [v["name"] for v in _bp2])
_m2 = gvs.pick_candidates([{"name": "ru-ru-concierge-2", "gender": "m", "language_code": "ru-RU", "persona": "Polite"},
                           {"name": "ru-ru-guide-1", "gender": "m", "language_code": "ru-RU",
                            "persona": "Narrator, Storyteller"},
                           {"name": "ru-ru-host-7", "gender": "m", "language_code": "ru-RU"}],
                          gvs.ROLES["male-calm"], "calm", ["ru"], [], 5)
check("кастинг: «как concierge» по id даже при персоне Google; «storyteller» из персоны свободным текстом",
      [v["name"] for v in _m2][:2] == ["ru-ru-concierge-2", "ru-ru-guide-1"]
      and "как concierge" in _m2[0]["why"] and "как storyteller" in _m2[1]["why"], [(v["name"], v["why"]) for v in _m2])
_out = io.StringIO()
with contextlib.redirect_stdout(_out):
    gvs._print_funnel({**_st, "lang_ok": 0}, types.SimpleNamespace(lang=["ky"], region=None), show_samples=True)
check("кастинг: нет голосов нужного языка — печатаем, какие языки есть, и что Google пишет о голосах",
      "Языки дикторов в библиотеке" in _out.getvalue() and "Что Google пишет о голосах" in _out.getvalue(), _out.getvalue()[-300:])

# полный прогон кастинга на поддельном Google: записи ky + ru, пауза, одна страница
class _FakeGoogle:
    def __init__(self, url, **kw):
        self.sent, self.voice, self.out = [], None, []
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False
    async def send(self, data):
        m = json.loads(data)
        self.sent.append(m)
        if "setup" in m:
            self.voice = m["setup"]["generationConfig"]["speechConfig"]["voiceConfig"]["prebuiltVoiceConfig"]["voiceName"]
            self.out.append({"setupComplete": {}} if self.voice != "broken-1" else {"error": "voice not found"})
        else:
            pcm = base64.b64encode(b"\x01\x00" * 2400).decode()
            self.out += [{"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": pcm}}]},
                                            "outputTranscription": {"text": "ок"}}},
                         {"serverContent": {"turnComplete": True}}]
    async def recv(self):
        await asyncio.sleep(0.001)
        return json.dumps(self.out.pop(0))
_fake_sessions = []
def _fake_connect(url, **kw):
    ws = _FakeGoogle(url, **kw)
    _fake_sessions.append(ws)
    return ws
import tempfile
_real_connect, _real_list = _ws.connect, gv.list_library
_ws.connect = _fake_connect
gv.list_library = lambda key, **kw: [v for v in _lib if not kw.get("gender") or v["gender"] == kw["gender"][0]]
gvs._lookup = lambda key, name: {"name": name, "gender": "m", "language_code": name[:2] + "-" + name[3:5].upper()}
gvs.R2 = None
import backend.services.r2_storage as _r2m
_r2_avail = _r2m.R2StorageService.objects_available
_r2m.R2StorageService.objects_available = classmethod(lambda cls: False)
_tmp = tempfile.mkdtemp()
_args = types.SimpleNamespace(casting="female-velvet", style=None, key="k", rounds=2, lang=["ru", "tr", "az"],
                              region=None, max=3, type="prebuilt", no_reference=False, no_classics=False,
                              also=["broken-1"], dry=False, parallel=3, out=_tmp, model="gemini-4-live")
try:
    asyncio.run(asyncio.wait_for(gvs.casting(_args), 30))
finally:
    _ws.connect, gv.list_library = _real_connect, _real_list
    _r2m.R2StorageService.objects_available = _r2_avail
_dirs = [d for d in os.listdir(_tmp) if d.startswith("casting-female-velvet-")]
_folder = os.path.join(_tmp, _dirs[0]) if _dirs else _tmp
_files = os.listdir(_folder)
_page = open(os.path.join(_folder, [f for f in _files if f.endswith(".html")][0]), encoding="utf-8").read() if any(
    f.endswith(".html") for f in _files) else ""
_sum = json.load(open(os.path.join(_folder, "summary.json"), encoding="utf-8")) if "summary.json" in _files else {}
check("прогон кастинга: 8 классических + 1 ручной + 3 из библиотеки, по две записи у каждого рабочего голоса",
      len(_sum.get("voices", [])) == 12 and sum(f.endswith(".wav") for f in _files) == 22, (len(_sum.get("voices", [])), len(_files)))
_setups = [m["setup"] for w in _fake_sessions for m in w.sent if "setup" in m]
_ky = [s for s in _setups if s["generationConfig"]["speechConfig"].get("languageCode") == "ky"]
check("кыргызская фраза — с языком голоса ky и правилом произношения по-кыргызски, в характере роли",
      _ky and all("эне тилиң" in s["systemInstruction"]["parts"][0]["text"]
                  and vs.STYLES["charming"]["hint"] in s["systemInstruction"]["parts"][0]["text"] for s in _ky))
_texts = [m["realtimeInput"]["text"] for w in _fake_sessions for m in w.sent if "realtimeInput" in m]
check("фразы продавца одинаковые у всех голосов (ky и ru из характера) + короткие реплики для паузы",
      sum(vs.STYLES["charming"]["sample"]["ky"] in t for t in _texts) == 11
      and sum(vs.STYLES["charming"]["sample"]["ru"] in t for t in _texts) == 11
      and sum("Ооба, болот." in t for t in _texts) == 11)
check("страница: номера, характер, обе фразы, пауза, сбойный голос с причиной, команда --add с характером",
      'class="num">1<' in _page and "Обаятельный" in _page and vs.STYLES["charming"]["sample"]["ky"] in _page
      and "Пауза перед ответом:" in _page and "voice not found" in _page
      and "--add Sulafat --title &quot;бархатный, молодой&quot; --style charming" in _page)
check("страница: классические помечены «уже в кабинете», пауза относительно классических",
      "уже в кабинете" in _page and "к классическим" in _page)

# --add с характером: библиотека и классический голос (только характер и подпись)
_eng2 = create_engine("sqlite://")
GeminiLibraryVoice.__table__.create(_eng2)
_S2 = sessionmaker(bind=_eng2)
gvs._session = lambda: _S2()
gvs._lookup = lambda key, name: {"name": name, "gender": "f", "language_code": "tr-TR", "description": "husky"}
gvs.add(types.SimpleNamespace(key="k", title="бархатный", gender=None, style="charming"), ["tr-tr-husky-1"])
gvs.add(types.SimpleNamespace(key="k", title=None, gender=None, style="warm"), ["sulafat"])
gvs.add(types.SimpleNamespace(key="k", title=None, gender=None, style=None), ["Kore"])
_rows = {r.voice_name: r for r in _S2().query(GeminiLibraryVoice)}
check("--add --style: голос библиотеки с характером, классический — строка только с характером, без --style — пропуск",
      _rows["tr-tr-husky-1"].style == "charming" and _rows["tr-tr-husky-1"].title == "бархатный"
      and _rows["Sulafat"].style == "warm" and _rows["Sulafat"].title is None and "Kore" not in _rows, list(_rows))
gv.invalidate()

# --voice-check: высота голоса без ушей (владелец 04.12.2026: на кастинге девушек звучали парни)
import numpy as _np
import re
def _tone(hz, sec=1.5, rate=24000):
    t = _np.arange(int(rate * sec)) / rate
    sig = sum(_np.sin(2 * _np.pi * hz * k * t) / k for k in (1, 2, 3, 4))
    return (sig / _np.abs(sig).max() * 8000).astype(_np.int16).tobytes()
check("высота голоса: 110 Гц — мужской, 220 Гц — женский, тишина — не ясно",
      abs(gvs.pitch_hz(_tone(110)) - 110) < 4 and gvs.pitch_gender(gvs.pitch_hz(_tone(110))) == "мужской"
      and abs(gvs.pitch_hz(_tone(220)) - 220) < 6 and gvs.pitch_gender(gvs.pitch_hz(_tone(220))) == "женский"
      and gvs.pitch_hz(b"\x00\x00" * 24000) is None and gvs.pitch_gender(None) == "не ясно")
check("setup: голос в voiceConfig.voice или в prebuiltVoiceConfig.voiceName",
      gvs._setup("m", "en-gb-x-1", "ru", field="voice")["generationConfig"]["speechConfig"]["voiceConfig"] == {"voice": "en-gb-x-1"}
      and gvs._setup("m", "Kore", "ru")["generationConfig"]["speechConfig"]["voiceConfig"]
      == {"prebuiltVoiceConfig": {"voiceName": "Kore"}})

class _PitchGoogle(_FakeGoogle):
    """Женский голос библиотеки по voiceName звучит мужским (как услышал владелец), по voice — женским."""
    async def send(self, data):
        m = json.loads(data)
        self.sent.append(m)
        if "setup" in m:
            vc = m["setup"]["generationConfig"]["speechConfig"]["voiceConfig"]
            self.voice, self.field = (vc["voice"], "voice") if "voice" in vc else (vc["prebuiltVoiceConfig"]["voiceName"], "name")
            self.out.append({"setupComplete": {}})
        else:
            hz = {"Kore": 220, "Puck": 115}.get(self.voice, 110 if self.field == "name" else 230)
            pcm = base64.b64encode(_tone(hz)).decode()
            self.out += [{"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": pcm}}]}}},
                         {"serverContent": {"turnComplete": True}}]
_ws.connect = lambda url, **kw: _PitchGoogle(url, **kw)
_raw_lib = gvs._raw_library
gvs._raw_library = lambda key, g: ([{"id": "en-gb-commercial-9", "gender": "female", "displayName": "Commercial 9"}]
                                   if g == "female" else
                                   [{"id": "en-gb-commercial-9", "gender": "male"}, {"id": "Puck", "gender": "male"}])
_out = io.StringIO()
try:
    with contextlib.redirect_stdout(_out):
        asyncio.run(asyncio.wait_for(gvs.voice_check(types.SimpleNamespace(
            voice_check=["en-gb-commercial-9"], key="k", model="gemini-4-live", parallel=3)), 30))
finally:
    _ws.connect, gvs._raw_library = _real_connect, _raw_lib
_vc = _out.getvalue()
_line = next((l for l in _vc.splitlines() if l.strip().startswith("en-gb-commercial-9 ") and "по списку Google" in l), "")
check("--voice-check: одинаковые имена у женских и мужских видны, у голоса — оба способа с высотой и полом",
      "одинаковых имён у женских и мужских: 1" in _vc and re.search(r"prebuiltVoiceConfig\.voiceName: 1[01]\d Гц → мужской", _line)
      and re.search(r"voiceConfig\.voice: 2[23]\d Гц → женский", _line) and "Kore" in _vc and "Puck" in _vc, _line or _vc[-600:])

check("кастинг: пол диктора первой строкой подсказки (девушки звучали парнями из-за «Ты энергичный продавец»)",
      gvs._casting_system("ky", "energetic", "f")[0].startswith(gvs.GENDER_LINES["f"])
      and gvs._casting_system("ru", "humor", "m")[0].startswith(gvs.GENDER_LINES["m"])
      and not gvs._casting_system("ky", "energetic")[0].startswith("Ты девушка")
      and all(s_["systemInstruction"]["parts"][0]["text"].startswith(gvs.GENDER_LINES["f"]) for s_ in _setups))

class _StyleGoogle(_PitchGoogle):
    """Женский голос с подсказкой характера без пола звучит мужским, со строкой пола — женским."""
    async def send(self, data):
        m = json.loads(data)
        if "setup" in m:
            self.female_line = m["setup"]["systemInstruction"]["parts"][0]["text"].startswith("Ты девушка")
        elif "realtimeInput" in m and self.voice not in ("Kore", "Puck"):
            self.sent.append(m)
            pcm = base64.b64encode(_tone(230 if self.female_line else 110)).decode()
            self.out += [{"serverContent": {"modelTurn": {"parts": [{"inlineData": {"data": pcm}}]}}},
                         {"serverContent": {"turnComplete": True}}]
            return
        await super().send(data)
_ws.connect = lambda url, **kw: _StyleGoogle(url, **kw)
gvs._raw_library = lambda key, g: ([{"id": "en-gb-commercial-9", "gender": "female"}, {"id": "kore", "gender": "female"}]
                                   if g == "female" else [{"id": "puck", "gender": "male"}])
_out = io.StringIO()
try:
    with contextlib.redirect_stdout(_out):
        asyncio.run(asyncio.wait_for(gvs.voice_check(types.SimpleNamespace(
            voice_check=["en-gb-commercial-9"], key="k", model="gemini-4-live", parallel=3, style="energetic")), 30))
finally:
    _ws.connect, gvs._raw_library = _real_connect, _raw_lib
_vc = _out.getvalue()
_line = next((l for l in _vc.splitlines() if l.strip().startswith("en-gb-commercial-9 ") and "по списку Google" in l), "")
check("--voice-check --style: подсказка кастинга без пола → мужской, с полом → женский; Kore по списку (регистр)",
      re.search(r"кастинг как был: 1[01]\d Гц → мужской", _line) and re.search(r"пол диктора: 2[23]\d Гц → женский", _line)
      and "одинаковых имён у женских и мужских: 0" in _vc
      and re.search(r"Kore\s+по списку Google женский", _vc) and "Не тем полом звучат: en-gb-commercial-9 — подсказка кастинга уводит голос" in _vc
      and "Kore," not in _vc.split("Не тем полом звучат:")[-1], _line or _vc[-600:])

# --add / --refresh: данные голоса по id из полного списка (поиск Google по id голос не находит — 05.12.2026)
_full = {"female": [{"name": "es-419-commercial-6", "gender": "f", "language_code": "es-419", "accent": "Mexico",
                     "description": "23-year-old Influencer"}],
         "male": [{"name": "en-nz-commercial-2", "gender": "m", "language_code": "en-NZ", "description": "guy"}],
         "neutral": []}
_calls = []
def _fake_list(key, **kw):
    _calls.append(kw)
    if kw.get("search"):
        return [{"name": "es-419-commercial-60", "gender": "f"}]      # поиск по подписи — не тот голос
    return list(_full.get(kw.get("gender"), []))
_real_list2 = gv.list_library
gv.list_library = _fake_list
gvs._lookup = _orig_lookup
gvs._LIBRARY_INDEX.clear()
try:
    _lk = gvs._lookup("k", "ES-419-commercial-6")
    _lk2 = gvs._lookup("k", "en-nz-commercial-2")
    _out = io.StringIO()
    with contextlib.redirect_stdout(_out):
        _lk3 = gvs._lookup("k", "nobody-1")
    check("--add: голос библиотеки по id из полного списка (пол, язык), список читается один раз; нет у Google — пометка",
          _lk.get("gender") == "f" and _lk.get("language_code") == "es-419" and _lk2.get("gender") == "m"
          and sum(1 for c in _calls if not c.get("search")) == 3 and _lk3 == {"name": "nobody-1"}
          and "пол и язык не записаны" in _out.getvalue(), (_lk, _calls))
    _eng3 = create_engine("sqlite://")
    GeminiLibraryVoice.__table__.create(_eng3)
    _S3 = sessionmaker(bind=_eng3)
    _db3 = _S3()
    _db3.add_all([GeminiLibraryVoice(voice_name="es-419-commercial-6", title="бархатная", style="charming"),
                  GeminiLibraryVoice(voice_name="en-nz-commercial-2", title="парень", gender="m", language_code="en-NZ",
                                     description="старое"),
                  GeminiLibraryVoice(voice_name="Sulafat", style="warm")])
    _db3.commit()
    gvs._session = lambda: _S3()
    with contextlib.redirect_stdout(io.StringIO()):
        gvs.refresh(types.SimpleNamespace(key="k"))
    _r3 = {r.voice_name: r for r in _S3().query(GeminiLibraryVoice)}
    check("--refresh: пустые пол/язык/описание дописаны, подпись и характер как были; заполненные и классические не тронуты",
          _r3["es-419-commercial-6"].gender == "f" and _r3["es-419-commercial-6"].language_code == "es-419"
          and _r3["es-419-commercial-6"].title == "бархатная" and _r3["es-419-commercial-6"].style == "charming"
          and _r3["en-nz-commercial-2"].description == "старое" and _r3["Sulafat"].gender is None,
          {k: (r.gender, r.language_code, r.title, r.style) for k, r in _r3.items()})
finally:
    gv.list_library = _real_list2
    gv.invalidate()

print(f"\nПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
