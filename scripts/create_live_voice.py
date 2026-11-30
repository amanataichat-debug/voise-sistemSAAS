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

# ─── 29.11.2026, вторая версия (aizhan2 / sezim2 / kamila2). Тест-звонки владельца: 1) Айжан — живее всех,
# 2) Сезим, 3) Камила (ровнее высота голоса, разброс 2,3 полутона против 3,0 у Айжан по voice_listen.py; по
# разбору — книжное «көмөктөшөт», «ватсап» латиницей, проглоченные окончания). По docs OpenAI custom-voices /
# live-prompting: «real adult in a one-to-one conversation, not a television announcer», «complete word endings,
# intelligible consonants, natural breaths», «avoid synthetic buzz… announcer cadence», акцент «audible and
# sustained throughout», двуязычный голос — «describe how the voice should sound in each language» + оба языка в
# script_hint, «change one quality at a time». Поэтому: у Айжан качества голоса те же, добавлены только общие
# блоки (запись, языки, телефон); Сезим — темп спокойнее; Камила — выше и «вперёд» (низкий интимный тембр
# на линии 8 кГц глохнет). Первая версия остаётся в реестре для сравнения.
_RECORDING_V2 = (
    "Recording and realism: sounds like a real adult in a one-to-one phone conversation — not a radio or "
    "television announcer, not an audiobook narrator, not theatrical. Intelligible consonants, "
    "complete word endings in both languages, light natural breaths. No synthetic buzz, no metallic or robotic "
    "flatness, no breathy whisper, no vocal fry. Natural, varied sentence melody: questions rise like real "
    "questions, statements settle, key words get a small lively lift."
)
_LANGS_V2 = (
    "Languages and accent: a native of Bishkek, fully bilingual, equally warm in both. "
    "Russian: everyday spoken Russian with standard, Moscow-like pronunciation, natural Russian stress and melody, "
    "relaxed and simple, no accent, no bookish tone. Kyrgyz: native urban Bishkek Kyrgyz, "
    "audible and sustained in every Kyrgyz sentence — clear rounded vowels ө and ү, the ң sound, natural Kyrgyz "
    "stress and sentence melody, every suffix pronounced to the end; Russian everyday words inside Kyrgyz sound "
    "natural, the way people in Bishkek mix them. No rural dialect, no Kazakh-like sound, no Russian accent in Kyrgyz."
)
_PHONE_V2 = (
    "Phone: a warm, forward mid-range presence that stays rich and clear on a narrowband line."
)
_DELIVERY_V2 = (
    "Delivery: a confident, warm consultant who enjoys people — relaxed, curious and attentive, never reading aloud. "
    "A smile you can hear; emotionally responsive: a soft natural laugh when something is funny, genuine delight, "
    "quiet sympathy, curious surprise. Short listening sounds (aha, mm, ооба) come easily."
)
_SCRIPT_V2 = (
    "Алло, здравствуйте! Ага, слышу вас хорошо. Угу… понимаю, клиенты пишут, а ответить некому — обидно, да? "
    "Смотрите, как у нас: заявка пришла — отвечаем сразу, хоть в ватсапе, хоть по телефону. Стоит семь тысяч "
    "пятьсот сомов в месяц. Ха-ха, нет-нет, это все сначала так говорят! Давайте посчитаем: один менеджер — это "
    "сколько в месяц? Вот. Мм, отлично. Тогда пришлю ссылку в ватсап прямо сейчас, а завтра в десять созвонимся — "
    "удобно?\n"
    "Саламатсызбы! Ооба, угуп жатам. Ыя, ыя… түшүнөм, клиент жазат, жооп бере турган адам жок — ошол жаман да. "
    "Карасаңыз, бизде мындай: заявка келээри менен дароо жооп беребиз, ватсаптан да, телефондон да. Айына жети "
    "миң беш жүз сом. Ха-ха, жок-жок, баары адегенде ушинтип айтат! Келиңиз, бирге эсептеп көрөлү: бир менеджер "
    "айына канча турат? Ошо. Мм, сонун. Анда азыр ватсапка ссылка жиберем, эртең саат ондо сүйлөшөбүз — ыңгайлуубу?"
)


def _v2(person: str) -> str:
    return " ".join((person, _DELIVERY_V2, _RECORDING_V2, _PHONE_V2, _LANGS_V2))


PRESETS.update({
    "aizhan2": {
        "voice_id": "voice_6b0cb4515bec819195d80e3cdece776e",  # создан 29.11.2026 (та же организация OpenAI, что прод)
        "title": "Айжан 2 — нежный мягкий женский (рус + кырг)",
        "gender": "f",
        "prompt": _v2("An original fictional adult woman's voice from Bishkek, Kyrgyzstan. Presentation: soft and very "
                      "feminine, tender but grown-up and confident. Age: perceived 25–30. Pitch: mid, gentle and "
                      "light, not childlike. Timbre: soft, silky, warm and rounded. Texture: smooth, satin-like. "
                      "Loudness: gentle, moderate vocal effort, calm and close. Speech rate: calm, medium-slow, never "
                      "rushed. Distinctiveness: moderately distinctive, sweet without being sugary."),
        "script": _SCRIPT_V2,
    },
    "sezim2": {
        "voice_id": "voice_6b0cb460d81c8191859e0c2126142864",  # создан 29.11.2026 (та же организация OpenAI, что прод)
        "title": "Сезим 2 — тёплый звонкий женский (рус + кырг)",
        "gender": "f",
        "prompt": _v2("An original fictional adult woman's voice from Bishkek, Kyrgyzstan. Presentation: feminine, "
                      "bright and charming. Age: perceived 25–30. Pitch: mid with a lively, musical lift, never "
                      "shrill. Timbre: warm and clear with a velvety, rounded core. Texture: smooth and clean. "
                      "Loudness: moderate, energetic but never loud. Speech rate: medium — lively but unhurried, "
                      "easy to follow. Distinctiveness: moderately distinctive, cheerful, laughs easily."),
        "script": _SCRIPT_V2,
    },
    "kamila2": {
        "voice_id": "voice_6b0cb4743d488191b6773164ead92a2b",  # создан 29.11.2026 (та же организация OpenAI, что прод)
        "title": "Камила 2 — бархатный женский (рус + кырг)",
        "gender": "f",
        "prompt": _v2("An original fictional adult woman's voice from Bishkek, Kyrgyzstan. Presentation: clearly "
                      "feminine, elegant and pleasant. Age: perceived 27–33. Pitch: mid-low and relaxed — warm, not "
                      "deep, never thin or shrill. Timbre: velvety, warm and rich with a soft round resonance. "
                      "Texture: smooth and clean. Loudness: moderate and present, speaking forward to the listener, "
                      "not hushed. Speech rate: relaxed medium with natural micro-pauses. Distinctiveness: "
                      "moderately distinctive, memorable and soothing."),
        "script": _SCRIPT_V2,
    },
})
SALON2_PRESETS = ("aizhan2", "sezim2", "kamila2")

# ─── 30.11.2026: стенд и тест-звонки владельца — лучше всех Айжан 1 (приятнее, чище, эмпатичнее, логичнее,
# голос стабильнее); вторая версия у всех вышла хуже. Просьба: то же описание, только голос моложе
# (около 18–20, студентка) и подтянуть кыргызский. По docs OpenAI — одно качество за раз, поэтому:
# aizhan_young — описание Айжан 1 слово в слово, меняется ТОЛЬКО возраст (и высота чуть легче под возраст),
#   тот же образец речи; голос взрослый (детские голоса OpenAI запрещает), «молодая студентка».
# aizhan_young_ky — то же описание, что у aizhan_young, но образец речи кыргызский первым и длиннее (docs:
#   «use sample text in the script_hint in the language you want the voice to speak»).
_AIZHAN_YOUNG = PRESETS["aizhan"]["prompt"].replace(
    "tender but grown-up and confident. Age: perceived 25–30. Pitch: mid, gentle and light, not childlike.",
    "youthful, tender and confident. Age: a young adult woman in her early twenties (perceived 20–23), like a "
    "friendly university student — fresh and bright, yet clearly adult. Pitch: mid, slightly lighter, gentle, "
    "not childlike.")
assert _AIZHAN_YOUNG != PRESETS["aizhan"]["prompt"]
_SCRIPT_KY_FIRST = (
    "Саламатсызбы! Ооба, угуп жатам. Ыя, ыя… Ой, жакшы болду чалганыңыз! Белге массаж бир саат, үч миң сом турат. "
    "Ха-ха, жок-жок, баары адегенде ушинтип сурашат, тынчсызданбаңыз! Эртең саат ондо же экиде келсеңиз болот — "
    "кайсынысы ыңгайлуу? Мм, сонун, эртең саат экиге жазып койдум. Аа, түшүнөм, бел ооруса аябай жаман да, чебер "
    "абайлап жасайт. Дарек: Киев көчөсү, жүз жыйырма эки, үчүнчү кабат. Ватсапка да жиберип коёюн. Дагы суроо "
    "болсо, тартынбай чалып коюңуз. Рахмат, күтөбүз, жакшы күн болсун!\n"
    "Алло, здравствуйте! Ага, слышу вас. Массаж спины — час, три тысячи сомов. Ха-ха, это все спрашивают! Завтра "
    "в десять или в два — как удобнее? Отлично, записала вас на два. Ждём вас, хорошего дня!"
)
PRESETS.update({
    "aizhan_young": {
        "voice_id": "voice_6b0cfa0d30c48191b5349ed6c48a17a8",  # создан 30.11.2026
        "title": "Айжан молодая — нежный женский, 20+ (рус + кырг)",
        "gender": "f",
        "prompt": _AIZHAN_YOUNG,
        "script": _SCRIPT_SALON,
    },
    "aizhan_young_ky": {
        "voice_id": "voice_6b0cfa5dedc4819184cacde692dee5cc",  # создан 30.11.2026
        "title": "Айжан молодая KY — нежный женский, 20+ (кырг + рус)",
        "gender": "f",
        "prompt": _AIZHAN_YOUNG,
        "script": _SCRIPT_KY_FIRST,
    },
})
YOUNG_PRESETS = ("aizhan_young", "aizhan_young_ky")

# ─── 30.11.2026, тест-звонки 4b5d1e2b (aizhan_young) и 759391d1 (aizhan_young_ky): кыргызский у KY стал намного
# лучше, но «как уставшим голосом, не хватает энергии, энтузиазма, позитива». Причина — в самом описании Айжан:
# «calm, medium-slow, never rushed», «gentle… calm and close», «relaxed» в подаче. Берём aizhan_young_ky (тот же
# кыргызский образец первым), меняем ТОЛЬКО энергию: громкость/усилие, темп, подача, «улыбка», тембр остаётся
# бархатным. Два уровня — выбрать на слух. + Интонация: у KY разброс высоты 2,25 пт против 2,9–3,0 у Айжан 1 и молодой
# (voice_listen), а доверие и теплоту женского голоса задаёт именно мелодия, не средняя высота (docs/voice_style_research.md). Образец речи — радостный, со смехом (OpenAI строит голос по нему).
def _energize(prompt: str, rate: str, extra: str) -> str:
    out = prompt
    for old, new in (
        ("soft and very feminine, youthful, tender and confident.",
         "very feminine, youthful, warm and radiant, upbeat and confident."),
        ("Timbre: soft, silky, warm and rounded.", "Timbre: velvety, silky, warm and rounded, with a bright, smiling top."),
        ("Loudness: gentle, moderate vocal effort, calm and close.",
         "Loudness: moderate, lively vocal effort — present and energetic, never shouting."),
        ("Speech rate: calm, medium-slow, never rushed.", rate),
        ("sweet without being sugary.", extra + " Intonation: melodic and expressive — wide, natural pitch glides on "
         "key words, questions clearly rise, a bright lift when pleased; never flat or monotone."),
        ("relaxed, confident and caring", "enthusiastic, confident and caring"),
    ):
        assert old in out, old
        out = out.replace(old, new)
    return out


_SCRIPT_JOY = (
    "Саламатсызбы! Ооба, ооба, угуп жатам! Ой, жакшы болду чалганыңыз! Ха-ха, чын эле! Белге массаж бир саат, "
    "үч миң сом турат. Жок-жок, кымбат эмес, ишениңиз — бир келсеңиз, дагы келгиңиз келет! Эртең саат ондо же "
    "экиде келсеңиз болот — кайсынысы ыңгайлуу? Ура, сонун! Эртең саат экиге жазып койдум. Аа, түшүнөм, бел ооруса "
    "аябай жаман да, чебер абайлап жасайт, ыраазы болосуз. Ватсапка дарегин азыр эле жиберем. Рахмат, күтөбүз, "
    "жакшы күн болсун!\n"
    "Алло, здравствуйте! Ой, как здорово, что позвонили! Ха-ха, да-да, все так спрашивают! Массаж спины — час, "
    "три тысячи сомов. Завтра в десять или в два? Отлично, записала! Ждём вас, хорошего дня!"
)
PRESETS.update({
    "aizhan_joy": {
        "voice_id": "voice_6b0d057b3ec88191a531afb9f948e69d",  # создан 30.11.2026 (с интонацией)
        "title": "Айжан энергия — бархатный живой женский (кырг + рус)",
        "gender": "f",
        "prompt": _energize(_AIZHAN_YOUNG,
                            "Speech rate: medium and lively, with a playful, bouncy rhythm; slows down only for numbers "
                            "and important details.",
                            "charming and infectious, positive energy you can hear, laughs easily."),
        "script": _SCRIPT_JOY,
    },
    "aizhan_joy2": {
        "voice_id": "voice_6b0d05a71d1481918c678eb184fe473e",  # создан 30.11.2026 (с интонацией)
        "title": "Айжан энергия+ — звонкий весёлый женский (кырг + рус)",
        "gender": "f",
        "prompt": _energize(_AIZHAN_YOUNG,
                            "Speech rate: medium-fast and bubbly, quick and playful, still clear and easy to follow; "
                            "slows down for numbers.",
                            "very charming, high positive energy and enthusiasm, smiles and laughs easily, never shrill "
                            "or childlike."),
        "script": _SCRIPT_JOY,
    },
})
JOY_PRESETS = ("aizhan_joy", "aizhan_joy2")

# ─── 30.11.2026: эталон владельца — запись живой девушки 22 лет (beb90380-audio.mp3, разбор gpt-audio + Praat):
# тёплый бархатный средне-низкий голос (≈217 Гц) с лёгкой хрипотцой на окончаниях, мелодия «волнами» (подъём на
# важном слове, плавный спад), короткие паузы перед ключевыми словами, растянутые гласные на эмоциональных словах,
# мягкий смешок, улыбка в голосе, «мм», «ага»; ведёт как хороший знакомый, юмор в тоне, энергия ровная и тёплая.
# Слушатель дал ей «30–35», хотя ей 22, — поэтому возраст задаём явно, а звучание берём из записи. Кыргызская часть
# и кыргызский образец первым — как у aizhan_young_ky. «A young woman of about 22» OpenAI отклоняет (500 «Voice
# generation failed» стабильно) — проходит «young adult woman in her early twenties (perceived 21–24)».
# (кыргызский там стал лучше). Хрипотца противоречит прежнему
# «no rasp», поэтому общий блок _PHONE_CLEAR здесь не используется.
_VELVET = (
    "An original fictional adult woman's voice from Bishkek, Kyrgyzstan. Presentation: very feminine, warm, friendly "
    "and lightly playful, confident. Age: a young adult woman in her early twenties (perceived 21–24), clearly "
    "adult. Pitch: mid-low for a young woman, "
    "grounded and relaxed, never thin or shrill. Timbre: velvety, warm and rich, enveloping, with a slight natural "
    "huskiness on phrase endings. Texture: smooth with a soft husky edge. Loudness: moderate and natural, calm but "
    "energetic. Speech rate: moderate and rhythmic; short expressive pauses before key words; vowels slightly "
    "stretched on emotional words. Intonation: wave-like — gentle rises on key words and smooth falls, questions rise "
    "softly, exclamations lift a little higher; never flat or monotone. Distinctiveness: distinctive and memorable. "
    "Delivery: like a close friend gently guiding you to a decision, never pushing; a warm smile you can hear, light "
    "teasing humour in the tone, soft short chuckles, easy mm and aha. Sounds like a real young woman in a one-to-one "
    "phone conversation, not an announcer; clear consonants and complete word endings in both languages, natural "
    "breaths, stays clear on a phone line. " + _BISHKEK_NATIVE
)
_SCRIPT_VELVET = (
    "Саламатсызбы! Мм, ооба, угуп жатам… Ой, жакшы болду чалганыңыз. Билесизби, эң негизгиси — адамды угуу да. Ха-ха, "
    "чын эле! Кээде эки ооз сөз эле жетет, маанайын түшүнгөнгө. Элестетиңиз: жакшы таң, ысык кофе, эч кандай "
    "кабатырлык жок… Сонун да? Белге массаж бир саат, үч миң сом. Эртең саат ондо же экиде — кайсынысы ыңгайлуу? "
    "Мм, макул, жазып койдум. Рахмат, күтөбүз!\n"
    "Алло, здравствуйте! Знаешь, мне кажется, самое важное в общении — умение слышать друг друга. Ха-ха, правда! Иногда хватает пары "
    "слов, чтобы понять настроение человека. Представь: прекрасное утро, горячий кофе и никаких забот… Здорово же? "
    "Отлично, записала вас на завтра, на два. Ждём!"
)
PRESETS.update({
    "aizhan_velvet": {
        "voice_id": "voice_6b0d113d91d081919a065d6e522eb459",  # создан 30.11.2026
        "title": "Айжан бархат — тёплый живой женский, 22 (кырг + рус)",
        "gender": "f",
        "prompt": _VELVET,
        "script": _SCRIPT_VELVET,
    },
})
VELVET_PRESETS = ("aizhan_velvet",)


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
    ap.add_argument("--preset", choices=sorted(PRESETS) + ["all", "salon", "salon2", "young", "joy", "velvet"],
                    help="all — все образцы; salon — Камила, Айжан, Сезим (29.11.2026); salon2 — их вторая версия; young — Айжан моложе; joy — Айжан энергичнее; velvet — по записи-эталону (30.11.2026)")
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
    if a.preset in ("all", "salon", "salon2", "young", "joy", "velvet"):
        if a.key or a.voice_id:
            ap.error("--preset all / salon создаёт несколько голосов сразу: без --key и --voice-id")
        names = {"all": PRESETS, "salon": SALON_PRESETS, "salon2": SALON2_PRESETS, "young": YOUNG_PRESETS, "joy": JOY_PRESETS, "velvet": VELVET_PRESETS}[a.preset]
        for name in names:
            vid = (PRESETS[name].get("voice_id") or "") if a.preset in ("salon2", "young", "joy", "velvet") else ""
            if vid:  # голос уже создан у OpenAI — только записать в базу
                sys.argv = [sys.argv[0], "--preset", name, "--voice-id", vid]
                main()
                continue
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
