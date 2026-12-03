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
import asyncio, base64, json, sys, types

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

print(f"\nПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
