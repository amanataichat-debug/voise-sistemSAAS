"""Свой голос GPT-Live по описанию (prompt-to-voice) — создать и подключить к платформе.

Запуск в Render Shell (нужен OPENAI_API_KEY и DATABASE_URL, как у сервера):

    python scripts/create_live_voice.py --list                 # свои голоса в базе
    python scripts/create_live_voice.py --preset all           # пересоздать Алию, Алию 2 и Азима (27.11.2026)
    python scripts/create_live_voice.py --preset aliya         # Алия — тёплый дикторский женский, рус + кырг
    python scripts/create_live_voice.py --preset aliya2        # Алия 2 — звонкий живой женский
    python scripts/create_live_voice.py --preset azim          # Азим — бархатный мужской
    python scripts/create_live_voice.py --preset salon         # Камила, Айжан, Сезим — бархатные женские (29.11.2026)
    python scripts/create_live_voice.py --preset kamila        # Камила — глубокий бархатный женский, рус + кырг
    python scripts/create_live_voice.py --preset aliya2 --key aliya_2   # если у «Алии 2» в базе другой key
    python scripts/create_live_voice.py --preset aliya --dry-run   # показать запрос, ничего не создавать
    python scripts/create_live_voice.py --preset aliya --voice-id voice_…   # подключить УЖЕ созданный голос (без нового)
    python scripts/create_live_voice.py --disable aliya        # убрать голос из выбора (звонки уйдут на голос по умолчанию)
    python scripts/create_live_voice.py --key mira --title "Мира" --gender f --prompt "..." --script "..."

Как это работает (OpenAI, docs «Custom voices», 21.11.2026): POST /v1/audio/voices {type: "prompt", name,
prompt, script_hint, model: "auto"} — создание бесплатное, минуты звонка по обычной цене GPT-Live, до 100
голосов на организацию. Каждый запуск создаёт НОВЫЙ голос (у OpenAI), в базе key обновляется на новый id.
После записи голос в течение минуты появляется в выборе «Голос Voksy Live» карточки и агента под подписью
title. Перед звонками клиентов — послушайте его тест-звонком по-русски и по-кыргызски: качество акцента
OpenAI не гарантирует, его надо проверить на слух.
"""
import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import backend.core.config  # noqa: F401  (первым: иначе циклический импорт backend.db.session)

API_URL = "https://api.openai.com/v1/audio/voices"

# Описание — по таблице качеств OpenAI (акцент, возраст, подача, высота, тембр, текстура, громкость, темп,
# узнаваемость). Двуязычный голос: в script_hint оба языка (совет OpenAI для bilingual voice).
# 27.11.2026 (владелец: «голос приятный, дикторский — Алия, Алия 2, мужской Азим; смех и эмоции»): прежнее описание
# прямо запрещало дикторскую подачу («not an announcer»). Теперь — поставленная, приятная речь радиоведущего, который
# говорит с ОДНИМ слушателем (разговорно, не зачитывает), чёткие согласные и плотная середина, чтобы голос не тонул в
# телефонной линии 8 кГц, без придыхания и хрипа (на линии это шум), живая улыбка и смех. Звук отдельно от поведения
# (совет OpenAI «Describe sound and behavior separately»): краткость, цель и перебивания — в инструкциях звонка.
# Каждый запуск создаёт НОВЫЙ голос у OpenAI; key в базе остаётся, карточки с ним сразу звонят новым голосом,
# прежний id скрипт печатает — вернуть: --preset <key> --voice-id <прежний id>.
_RU_KY_ACCENT = (
    "Bilingual. Speaks Russian like a native resident of Bishkek: standard Russian pronunciation, correct stress "
    "and natural Russian intonation, no foreign accent. Speaks Kyrgyz like a native urban Bishkek speaker: clear "
    "Kyrgyz vowels ө, ү, ы, natural Kyrgyz stress and sentence melody, everyday city register; Russian business "
    "words inside Kyrgyz speech (заказ, доставка, тариф) sound natural, not foreign. Keeps the same speaker "
    "identity, warmth and pitch in both languages."
)
_BROADCAST_PHONE = (
    "Polished, articulate, broadcast-quality delivery, like a warm radio host talking to one listener: pleasant and "
    "easy to listen to, yet relaxed and conversational, never reading aloud or announcing. Crisp consonants and a "
    "clear, forward mid-range presence that stays intelligible on a phone line; no breathiness, no vocal fry. "
    "Naturally expressive: a smile in the voice, light natural laughter and warm empathy, always the same voice."
)

# Короткие фразы, как на настоящем звонке: приветствие, цена цифрой, выбор из двух, подтверждение, сочувствие,
# прощание — по-русски и по-кыргызски (бишкекский аралаш).
_SCRIPT_F = (
    "Алло, здравствуйте! Да, слышу вас хорошо. Ой, отличный выбор, это наш хит. Восемь штук, восемьсот девяносто "
    "сомов. Доставка или заберёте сами? Хорошо, записала: к семи вечера привезём. Оплата наличными или картой? "
    "Отлично! Завтра в три есть свободное время, записываю? Ой, понимаю, неприятно вышло. Сейчас всё решим. "
    "Спасибо, хорошего вечера!\n"
    "Саламатсызбы! Ооба, угуп жатам. Ой, жакшы тандоо, бул биздин эң популярдуу роллубуз. Сегиз даана, сегиз жүз "
    "токсон сом. Доставка кылабызбы же өзүңүз аласызбы? Макул, жазып алдым: саат жетиге алып барабыз. Төлөм "
    "наличныйбы же карта мененби? Сонун! Эртең саат үчтө бош убакыт бар, жазып коёюнбу? Ой, түшүнөм, жаман "
    "болуптур. Азыр баарын чечебиз. Рахмат, жакшы кечки тамак!"
)
_SCRIPT_M = _SCRIPT_F.replace("Хорошо, записала:", "Хорошо, записал:")

PRESETS = {
    "aliya": {
        "title": "Алия — тёплый дикторский (рус + кырг)",
        "gender": "f",
        "prompt": ("An original adult feminine voice, perceived age 28–35, from Bishkek, Kyrgyzstan. Warm mid-range "
                   "pitch, rich, smooth, velvety timbre, clean texture, moderate vocal effort, medium conversational "
                   "pace, moderately distinctive. " + _BROADCAST_PHONE + " " + _RU_KY_ACCENT),
        "script": _SCRIPT_F,
    },
    "aliya2": {
        "title": "Алия 2 — звонкий живой (рус + кырг)",
        "gender": "f",
        "prompt": ("An original adult feminine voice, perceived age 24–30, from Bishkek, Kyrgyzstan. Slightly higher, "
                   "bright pitch, clear, sparkling timbre with a smooth texture, moderate vocal effort, lively "
                   "medium-brisk pace, moderately distinctive, sounds young and energetic but grown-up and "
                   "confident. " + _BROADCAST_PHONE + " " + _RU_KY_ACCENT),
        "script": _SCRIPT_F,
    },
    "azim": {
        "title": "Азим — бархатный мужской (рус + кырг)",
        "gender": "m",
        "prompt": ("An original adult masculine voice, perceived age 30–40, from Bishkek, Kyrgyzstan. Calm, confident "
                   "lower-middle pitch, warm, deep, resonant velvety timbre, clean smooth texture, moderate vocal "
                   "effort, steady medium pace, moderately distinctive. " + _BROADCAST_PHONE + " " + _RU_KY_ACCENT),
        "script": _SCRIPT_M,
    },
}


# ─── 29.11.2026, ветка 2911-live-voices: бархатные женские голоса «по салонам» (владелец: «Алия, Алия 2 — не то,
# нужен прям вау: бархатный, женственный, рус + кырг без акцента, эмоции, смех»). Описание — по таблице качеств
# OpenAI custom-voices, каждое качество отдельной фразой (accent, age, presentation, pitch, timbre, texture, loudness,
# speech rate, distinctiveness) + подача. Звук и поведение — отдельно: правила разговора остаются в инструкциях
# звонка. script_hint — живой отрывок звонка по-русски и по-кыргызски с поддакиваниями и смехом (это образец звучания
# для генерации голоса, агент его не произносит).
_BISHKEK_NATIVE = (
    "Accent: a native of Bishkek, fully bilingual. In Russian — standard, clean Russian pronunciation with natural "
    "Russian stress and melody, no foreign or regional accent. In Kyrgyz — native urban Bishkek Kyrgyz: clear vowels "
    "ө, ү, ы, natural Kyrgyz word stress and sentence melody, no rural dialect, every word ending pronounced; Russian "
    "everyday words inside Kyrgyz speech sound natural. The same person, warmth and pitch in both languages."
)
_PHONE_CLEAR = (
    "Clear consonants and a warm, forward mid-range presence, so the voice stays rich and easy to understand on a "
    "phone line. No breathiness, no vocal fry, no rasp."
)
_SALES_DELIVERY = (
    "Delivery: like a favourite consultant of a premium service talking to one client — relaxed, confident "
    "and caring, never reading aloud or announcing. A smile you can hear; emotionally responsive intonation: light, "
    "natural laughter, genuine delight, soft sympathy, curious surprise. Short listening sounds (aha, mm) feel natural."
)
_SCRIPT_SALON = (
    "Алло, здравствуйте! Ага, слышу вас отлично. Ой, как хорошо, что позвонили! Угу, понимаю… Массаж спины — час, "
    "три тысячи сомов. Ха-ха, нет-нет, это все спрашивают, не переживайте! Завтра в десять или в два — как вам "
    "удобнее? Мм, отлично, записала вас на завтра в два. Ой, сочувствую, когда спина болит — это так неприятно, "
    "мастер сделает всё бережно. Спасибо, ждём вас, хорошего вечера!\n"
    "Саламатсызбы! Ооба, угуп жатам. Ыя, ыя… Ой, жакшы болду чалганыңыз! Белге массаж бир саат, үч миң сом. Ха-ха, "
    "жок, баары ушинтип сурашат, тынчсызданбаңыз! Эртең саат ондо же экиде — кайсынысы ыңгайлуу? Мм, сонун, эртең "
    "саат экиге жазып койдум. Ой, түшүнөм, бел ооруса аябай жаман, чебер абайлап жасайт. Рахмат, күтөбүз, жакшы "
    "кечиңиз болсун!"
)

PRESETS.update({
    "kamila": {
        "title": "Камила — бархатный женский (рус + кырг)",
        "gender": "f",
        "prompt": ("An original fictional adult woman's voice from Bishkek, Kyrgyzstan. Presentation: clearly feminine, "
                   "elegant and pleasant. Age: perceived 28–34. Pitch: low-mid and relaxed, never thin or shrill. "
                   "Timbre: deep, velvety, warm and rich, with a soft, round chest resonance. Texture: smooth and "
                   "clean. Loudness: moderate, close and intimate vocal effort, as if speaking to one person. Speech "
                   "rate: unhurried and flowing, with natural micro-pauses. Distinctiveness: moderately distinctive, "
                   "memorable and soothing. " + _SALES_DELIVERY + " " + _PHONE_CLEAR + " " + _BISHKEK_NATIVE),
        "script": _SCRIPT_SALON,
    },
    "aizhan": {
        "title": "Айжан — нежный мягкий женский (рус + кырг)",
        "gender": "f",
        "prompt": ("An original fictional adult woman's voice from Bishkek, Kyrgyzstan. Presentation: soft and very "
                   "feminine, tender but grown-up and confident. Age: perceived 25–30. Pitch: mid, gentle and light, "
                   "not childlike. Timbre: soft, silky, warm and rounded. Texture: smooth, satin-like. Loudness: "
                   "gentle, moderate vocal effort, calm and close. Speech rate: calm, medium-slow, never rushed. "
                   "Distinctiveness: moderately distinctive, sweet without being sugary. " + _SALES_DELIVERY + " "
                   + _PHONE_CLEAR + " " + _BISHKEK_NATIVE),
        "script": _SCRIPT_SALON,
    },
    "sezim": {
        "title": "Сезим — тёплый звонкий женский (рус + кырг)",
        "gender": "f",
        "prompt": ("An original fictional adult woman's voice from Bishkek, Kyrgyzstan. Presentation: feminine, bright "
                   "and charming. Age: perceived 24–29. Pitch: mid with a lively, musical lift, never shrill. Timbre: "
                   "warm, clear and sparkling, with a velvety core. Texture: smooth and clean. Loudness: moderate, "
                   "energetic but never loud. Speech rate: medium-brisk and lively, easy to follow. Distinctiveness: "
                   "moderately distinctive, cheerful and infectious, laughs easily. " + _SALES_DELIVERY + " "
                   + _PHONE_CLEAR + " " + _BISHKEK_NATIVE),
        "script": _SCRIPT_SALON,
    },
})

SALON_PRESETS = ("kamila", "aizhan", "sezim")


def create_voice(api_key: str, name: str, prompt: str, script: str) -> dict:
    import httpx
    body = {"type": "prompt", "name": name, "prompt": prompt, "model": "auto"}
    if script:
        body["script_hint"] = script[:2000]
    r = httpx.post(API_URL, headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                   json=body, timeout=120)
    if r.status_code >= 400:
        raise SystemExit(f"OpenAI отклонил создание голоса ({r.status_code}): {r.text[:800]}")
    data = r.json()
    if not str(data.get("id") or "").startswith("voice"):
        raise SystemExit(f"Неожиданный ответ OpenAI: {json.dumps(data, ensure_ascii=False)[:800]}")
    return data


def save_voice(key: str, voice_id: str, title: str, gender: str, prompt: str, script: str) -> None:
    from backend.db.session import SessionLocal, engine
    from backend.models.base import Base
    from backend.models.live_voice import LiveCustomVoice
    Base.metadata.create_all(bind=engine, tables=[LiveCustomVoice.__table__], checkfirst=True)
    db = SessionLocal()
    try:
        row = db.query(LiveCustomVoice).filter(LiveCustomVoice.key == key).first()
        if row is None:
            row = LiveCustomVoice(key=key)
            db.add(row)
        elif row.voice_id and row.voice_id != voice_id:
            print(f"Прежний голос {key}: {row.voice_id} — вернуть: python scripts/create_live_voice.py "
                  f"--preset {key} --voice-id {row.voice_id}")
        row.voice_id, row.title, row.gender = voice_id, title, gender
        row.description, row.script_hint, row.active = prompt, script, True
        db.commit()
    finally:
        db.close()


def list_voices() -> None:
    from backend.db.session import SessionLocal
    from backend.models.live_voice import LiveCustomVoice
    db = SessionLocal()
    try:
        rows = db.query(LiveCustomVoice).order_by(LiveCustomVoice.id).all()
        if not rows:
            print("Своих голосов нет. Создать: python scripts/create_live_voice.py --preset aliya")
        for r in rows:
            print(f"{'✓' if r.active else '✗'} {r.key:12} {r.voice_id:30} {r.gender or '-'}  {r.title}")
    finally:
        db.close()


def disable(key: str) -> None:
    from backend.db.session import SessionLocal
    from backend.models.live_voice import LiveCustomVoice
    db = SessionLocal()
    try:
        row = db.query(LiveCustomVoice).filter(LiveCustomVoice.key == key).first()
        if not row:
            raise SystemExit(f"Голоса {key} нет")
        row.active = False
        db.commit()
        print(f"Голос {key} выключен: карточки с ним звонят голосом по умолчанию.")
    finally:
        db.close()


def main() -> None:
    from backend.services.live_voices import KEY_RE
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--disable")
    ap.add_argument("--preset", choices=sorted(PRESETS) + ["all", "salon"],
                    help="all — все образцы; salon — Камила, Айжан, Сезим (бархатные женские, 29.11.2026)")
    ap.add_argument("--key")
    ap.add_argument("--title")
    ap.add_argument("--gender", choices=["m", "f"])
    ap.add_argument("--prompt")
    ap.add_argument("--script", default="")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--voice-id", help="id уже созданного голоса OpenAI (voice_…): только записать в базу")
    a = ap.parse_args()
    if a.list:
        return list_voices()
    if a.disable:
        return disable(a.disable.strip().lower())
    if a.preset in ("all", "salon"):
        if a.key or a.voice_id:
            ap.error("--preset all / salon создаёт несколько голосов сразу: без --key и --voice-id")
        for name in (PRESETS if a.preset == "all" else SALON_PRESETS):
            sys.argv = [sys.argv[0], "--preset", name] + (["--dry-run"] if a.dry_run else [])
            main()
        return
    p = dict(PRESETS.get(a.preset) or {})
    key = (a.key or a.preset or "").strip().lower()
    title = a.title or p.get("title")
    gender = a.gender or p.get("gender")
    prompt = a.prompt or p.get("prompt")
    script = a.script or p.get("script", "")
    if not (key and title and prompt):
        ap.error("нужен --preset или --key, --title и --prompt")
    if not KEY_RE.match(key):
        ap.error("key — латиница в нижнем регистре, цифры и _, 2–40 символов (например aliya)")
    from backend.websockets.live_client import LIVE_VOICE_SET
    if key in LIVE_VOICE_SET:
        ap.error(f"{key} — имя встроенного голоса OpenAI, выберите другое")
    if a.dry_run:
        print(json.dumps({"type": "prompt", "name": title, "prompt": prompt, "script_hint": script[:2000],
                          "model": "auto"}, ensure_ascii=False, indent=2))
        return
    if a.voice_id:
        vid = a.voice_id.strip()
        if not vid.startswith("voice_"):
            ap.error("--voice-id — id вида voice_…")
        save_voice(key, vid, title, gender or "", prompt, script)
        print(f"Готово: голос «{title}» = {vid} подключён, в карточке — «{key}» (новый голос у OpenAI не создавался).")
        return
    api_key = os.getenv("OPENAI_API_KEY", "").strip()
    if not api_key:
        raise SystemExit("Нет OPENAI_API_KEY")
    data = create_voice(api_key, title, prompt, script)
    save_voice(key, data["id"], title, gender or "", prompt, script)
    print(f"Готово: голос «{title}» = {data['id']}, в карточке — «{key}».")
    print("Через минуту он появится в выборе «Голос Voksy Live». Проверьте тест-звонком по-русски и по-кыргызски.")


if __name__ == "__main__":
    main()
