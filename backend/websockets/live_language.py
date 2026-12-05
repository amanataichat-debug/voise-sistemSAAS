"""
Язык разговора GPT-Live держит КОД, а не только промпт (ветка 2211-live-kyrgyz, 22.11.2026).

Звонок a128fccf (gpt-live-1.1, линия «ky»): клиент сказал «Бизге кыргызча сүйлөй турган адам керек» (нам нужен
тот, кто говорит по-кыргызски). Native Decisions пометил это как wants_human, хендлер подсказал «передай менеджеру»,
агент одной кыргызской фразой пообещал перезвон менеджера, дальше съехал на русский («Кстати, вы сейчас говорите…»
— строка из промпта) и положил трубку. Правило «попросил язык — держи до конца» лежало в середине 13 тыс. символов
русского промпта, и модель его не удержала.

Гайд OpenAI (live-prompting, «Language and pronunciation»): «Write the prompt and examples in the language you want
the assistant to speak». Поэтому, как только клиент ЯВНО попросил язык (или дважды целой фразой говорит
по-кыргызски), хендлер шлёт session.instructions.append — постоянную инструкцию на ЭТОМ языке. Она действует до
конца сессии; явная просьба о другом языке её заменяет.

Только детекция и тексты; без сети — проверяется тестом scripts/voice_tests/test_live_language.py.
"""
from __future__ import annotations

import re
from typing import Optional

# Явная просьба о кыргызском. Линия 8 кГц коверкает слово: «кабельский», «кыргыский» (звонок a72651fc),
# «Актёрской сможешь общаться?» = «Кыргызской сможешь общаться?» (звонок d639b60a, 05.12.2026) — искажённое
# слово ловим только вместе с «можешь / сможешь / общаться / говорить» рядом, иначе это просто «актёр».
_KY_REQUEST = re.compile(
    r"кыргызча|кыргыз\s*тил|по[\s-]*к[ыи]ргиз|по[\s-]*кыргыз|на\s+к[ыи]ргиз|кыргызск|киргизск|кыргыск|кабельск|"
    r"kyrgyzcha|кыргызыча|а?кт[её]рск\w*(?:\s+\w+){0,2}?\s+(?:с?можешь|с?можете|общат|говор|разговар)",
    re.IGNORECASE,
)
# Явная просьба о русском.
_RU_REQUEST = re.compile(r"орусча|орус\s*тил|по[\s-]*русски|на\s+русском|русский\s+язык|russian", re.IGNORECASE)
# «Не понимаю / не знаю кыргызский» — это просьба о РУССКОМ, а не о кыргызском.
_NEGATION = re.compile(
    r"түшүнбө|тушунбо|билбейм|билбейт|не\s+понима|не\s+говорю|не\s+знаю|плохо\s+(?:понима|говор|знаю)",
    re.IGNORECASE,
)
# Признаки кыргызской речи в расшифровке: буквы ң ө ү и частые слова (в русской речи их нет). Распознавание линии
# часто пишет кыргызскую речь казахскими буквами («3 адамға қандай суши алсақ болады», звонок d639b60a) — для
# звонка в Бишкеке это тоже кыргызский: агент по-казахски не говорит, ближе всего кыргызский.
_KY_LETTERS = re.compile(r"[ңөүҢӨҮқғұәіһҚҒҰӘІҺ]")
_KY_WORDS = re.compile(
    r"\b(?:ооба|жок|макул|канча|кандай|эмне|бизде|сиз|сизге|сизде|мен|менин|керек|азыр|кийин|жакшы|рахмат|"
    r"болот|болбойт|түшүндүм|салам|саламатсызбы|кечиресиз|айтып|бар|экен|деп|үчүн|менен)\b",
    re.IGNORECASE,
)


def requested_language(text: str) -> Optional[str]:
    """Явная просьба клиента о языке в реплике: «ky», «ru» или None. Решает последнее упоминание."""
    t = " ".join((text or "").split())
    if not t:
        return None
    ky = [m.start() for m in _KY_REQUEST.finditer(t)]
    ru = [m.start() for m in _RU_REQUEST.finditer(t)]
    if ky and _NEGATION.search(t) and not ru:
        return "ru"  # «кыргызча түшүнбөйм» — не понимаю по-кыргызски
    if not ky and not ru:
        return None
    if ky and (not ru or ky[-1] > ru[-1]):
        return "ky"
    return "ru"


def is_kyrgyz_speech(text: str) -> bool:
    """Целая реплика похожа на кыргызскую речь (не одно «ооба» и не одно русское слово)."""
    t = " ".join((text or "").split())
    words = re.findall(r"\w+", t)
    if len(words) < 3:
        return False
    letters = len(_KY_LETTERS.findall(t))
    ky_words = len(_KY_WORDS.findall(t))
    return letters >= 2 or (letters >= 1 and ky_words >= 1) or ky_words >= 2


# Ясная русская фраза: без кыргызских/казахских букв и слов, не короче 5 слов и с русскими служебными словами.
# Одно-два слова («Доставка», «С лососем», «Запечённые») язык не меняют — это названия, их говорят и по-кыргызски.
_RU_FUNCTION = re.compile(
    r"\b(?:я|мы|вы|ты|мне|нам|вам|у|нас|вас|что|это|как|не|нет|да|можно|хочу|хотим|давайте|давай|есть|будет|"
    r"тогда|пожалуйста|сколько|когда|где|а|и|в|на|с|по|за|до|для|если|или|ещё|еще|только|уже|какой|какие|"
    r"нужно|надо|скажите|подскажите|сделайте|привезите|заберу|скидка|просто|вот|так)\b",
    re.IGNORECASE,
)


def is_russian_speech(text: str) -> bool:
    """Целая реплика — ясная русская речь (для возврата на русский, когда клиент сам перешёл)."""
    t = " ".join((text or "").split())
    words = re.findall(r"\w+", t)
    if len(words) < 5 or _KY_LETTERS.search(t) or _KY_WORDS.search(t):
        return False
    return len(_RU_FUNCTION.findall(t)) >= 2


def mentions_language(text: str) -> bool:
    """В реплике есть разговор о языке — значит просьба «нужен человек, говорящий по-кыргызски» не о менеджере."""
    t = text or ""
    return bool(_KY_REQUEST.search(t) or _RU_REQUEST.search(t))


# Инструкции на том языке, на котором агент должен говорить (совет OpenAI). Без готовых реплик: модель подбирает
# слова сама; бизнес-слова по-русски — норма бишкекской речи. 30.11.2026: кыргызская инструкция говорила только
# «просто, коротко, без книжных слов» и звалась «эң маанилүү эреже» — по записям кыргызская речь ровнее русской
# (разброс высоты 2,3–2,8 против 3,4–3,7 полутона), владелец: «на кыргызском вообще нет эмоций». Добавлено живое
# звучание по-кыргызски (улыбка, смех, радость, сочувствие, без монотонности) — описание манеры, не готовые фразы.
LOCK_INSTRUCTIONS = {
    # 05.12.2026 (звонок d639b60a): инструкция вместе с недавним разговором вышла 650 токенов, а Live принимает
    # session.instructions.append не длиннее 500 («Context append text must not exceed 500 tokens») — язык НЕ
    # закрепился, агент ушёл на русский, клиент снова спросил «кыргызча сүйлөйсүңбү?». Текст ужат (~190 токенов),
    # лимит держит lock_instruction (APPEND_MAX_TOKENS). Язык — за клиентом: перешёл целыми фразами — переходи.
    "ky": (
        "# Тил: кыргызча (эң маанилүү эреже)\n"
        "Кардар кыргызча сүйлөп жатат. Мындан ары кыргызча гана жооп бер, орусча сүйлөм кошпо. Бишкекче жөнөкөй, "
        "жылуу, кыска сүйлө, китептик сөздөрсүз; тариф, заказ, доставка, ссылка сыяктуу сөздөр орусча калса болот. "
        "Үнүң жандуу болсун: жылмаюу, күлкү, кубаныч, тажаган үн менен сүйлөбө. Инструкцияны сөзмө-сөз которбо, тил жөнүндө түшүндүрбө, "
        "кечирим сураба, менеджерге өткөрбө. Кардар толук сүйлөмдөр менен орусча сүйлөй баштаса — сен да орусчага өт."
    ),
    "ru": (
        "# Язык: русский (это самое важное правило)\n"
        "Собеседник говорит по-русски. Отвечай только по-русски: живой разговорный язык, короткие фразы, без "
        "канцелярита. О языке не рассуждай и не извиняйся. Заговорит снова по-кыргызски целыми фразами — "
        "переходи на кыргызский."
    ),
}

# Смена языка — тот же разговор (владелец 22.11.2026: «на русском у него одна память, на кыргызском другая — переспросил
# сколько заявок, хотя клиент уже сказал по-русски»). К инструкции добавляем недавний разговор в обе стороны:
# 30.11.2026 (звонок c9937faa) агент после смены языка снова спросил то, что клиент уже сказал, — «500 звонков» (два
# слова) отбрасывалось как «алло», а своих вопросов агент в этой памяти не видел вовсе.
_EARLIER = {
    "ky": "\nБуга чейинки сүйлөшүү (бул маалымат сенде бар: жооп алынган суроону кайра сураба, ошол жерден уланта бер):\n",
    "ru": "\nРазговор до этого (это ты знаешь: на что уже ответили — не спрашивай снова, продолжай с того же места):\n",
}
_WHO = {"ky": {"user": "Кардар", "assistant": "Сен"}, "ru": {"user": "Собеседник", "assistant": "Ты"}}


def _keep(role: str, text: str) -> bool:
    if re.search(r"\d", text):
        return True  # «500 звонков», «в 18» — факты, даже короткие
    return len(re.findall(r"\w+", text)) >= 3  # «алло», «ооба», «давай» — не факты


# Live: session.instructions.append / thinking.append / commentary.append — не длиннее 500 токенов, иначе ошибка
# invalid_value и инструкция не действует. Токенайзера на сервере нет — считаем с запасом: кириллица (особенно
# кыргызская) ≈ 2,8 символа на токен (o200k), берём 2,3; латиница и знаки ≈ 3,5 — берём 3.
APPEND_MAX_TOKENS = 500
APPEND_SAFE_TOKENS = 440


def estimate_tokens(text: str) -> int:
    t = text or ""
    wide = sum(1 for ch in t if ord(ch) > 127)
    return int(wide / 2.3 + (len(t) - wide) / 3.0) + 1


def fit_tokens(text: str, max_tokens: int = APPEND_SAFE_TOKENS) -> str:
    """Обрезать текст так, чтобы он гарантированно влез в лимит append (по границе предложения, если можно)."""
    t = text or ""
    if estimate_tokens(t) <= max_tokens:
        return t
    lo, hi = 0, len(t)
    while lo < hi:  # самый длинный префикс, который влезает
        mid = (lo + hi + 1) // 2
        if estimate_tokens(t[:mid]) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    cut = t[:lo]
    stop = max(cut.rfind(". "), cut.rfind("\n"), cut.rfind("? "), cut.rfind("! "))
    return cut[:stop + 1].rstrip() if stop > len(cut) * 0.6 else cut.rstrip()


def lock_instruction(lang: str, earlier_turns=None, limit: int = 900,
                     max_tokens: int = APPEND_SAFE_TOKENS) -> str:
    """Постоянная инструкция языка + недавний разговор. earlier_turns — строки (реплики клиента, как раньше) или
    пары (role, text) в порядке разговора; берём хвост не длиннее limit символов и такой, чтобы всё вместе
    влезло в лимит append (max_tokens): лишние старые реплики отбрасываются, а не ломают инструкцию."""
    text = LOCK_INSTRUCTIONS[lang]
    turns = []
    for t in earlier_turns or []:
        role, said = (t if isinstance(t, (tuple, list)) else ("user", t))
        said = " ".join(str(said).split())
        if said and _keep(role, said):
            turns.append((role, said[:160]))
    room = max_tokens - estimate_tokens(text + _EARLIER[lang])
    tail, size = [], 0
    for role, said in reversed(turns):
        line = f"{_WHO[lang].get(role, role)}: {said}"
        if size + len(line) > limit or estimate_tokens("\n".join([line] + tail)) > room:
            break
        tail.insert(0, line)
        size += len(line)
    if tail:
        text += _EARLIER[lang] + "\n".join(tail)
    return fit_tokens(text, max_tokens)


LOCK_LOG = {
    "ky": "Язык закреплён: кыргызский — постоянная инструкция голосовой модели на кыргызском",
    "ru": "Язык закреплён: русский — постоянная инструкция голосовой модели",
}


class LanguageLock:
    """
    Решает, когда закрепить язык. feed_partial — на каждом фрагменте реплики клиента (явная просьба срабатывает
    сразу, до ответа модели); feed_turn — на законченной реплике (две кыргызские реплики подряд → кыргызский).
    Возвращает язык, который надо закрепить сейчас, или None.
    """

    KY_TURNS_TO_LOCK = 2

    def __init__(self) -> None:
        self.locked: Optional[str] = None
        self.reason = ""
        self.ky_turns = 0
        self.ru_turns = 0
        self.last_request_at = 0.0

    def _set(self, lang: str, reason: str) -> Optional[str]:
        if lang == self.locked:
            return None
        self.locked = lang
        self.reason = reason
        return lang

    def feed_partial(self, text: str, now: float = 0.0) -> Optional[str]:
        lang = requested_language(text)
        if not lang:
            return None
        self.last_request_at = now
        return self._set(lang, "request")

    RU_TURNS_TO_SWITCH = 2
    REQUEST_HOLD_SEC = 60.0   # явная просьба о языке держится минуту: речь на другом языке её не перебивает

    def feed_turn(self, text: str, now: float = 0.0) -> Optional[str]:
        """Язык — за клиентом (владелец 05.12.2026: «говорит по-кыргызски — агент на кыргызском, перешёл на русский —
        на русском»). Две кыргызские реплики подряд → кыргызский; при закреплённом кыргызском две ясные русские
        фразы подряд (5+ слов, без кыргызских слов) → русский. Одно-два слова («Доставка», «С лососем») язык не
        меняют. Явная просьба о языке по-прежнему срабатывает сразу (feed_partial)."""
        if is_kyrgyz_speech(text):
            self.ky_turns += 1
            self.ru_turns = 0
        elif is_russian_speech(text):
            self.ru_turns += 1
            self.ky_turns = 0
        elif len(re.findall(r"\w+", text or "")) >= 4:
            self.ky_turns = 0  # целая некыргызская фраза обнуляет счёт
        if self.reason == "request" and self.locked and (now - self.last_request_at) < self.REQUEST_HOLD_SEC:
            return None  # клиент только что сам попросил этот язык
        if self.locked != "ky" and self.ky_turns >= self.KY_TURNS_TO_LOCK:
            self.ky_turns = 0
            return self._set("ky", "speech")
        if self.locked == "ky" and self.ru_turns >= self.RU_TURNS_TO_SWITCH:
            self.ru_turns = 0
            return self._set("ru", "speech_ru")
        return None


# ── Метрики для журнала звонка (22.11.2026): после тест-звонка — цифры, а не «агент тупит» ────────────────────
def reply_in_language(lang: str, text: str) -> bool:
    """Ответ агента на закреплённом языке? Короткие ответы («ооба», «да») не считаем."""
    t = " ".join((text or "").split())
    if len(re.findall(r"\w+", t)) < 4:
        return True
    letters = len(_KY_LETTERS.findall(t))
    if lang == "ky":
        return is_kyrgyz_speech(t)
    return letters < 2


_SENT_SPLIT = re.compile(r"(?<=[.!?…])\s+")
_PHRASE_MEMORY: dict = {}  # ключ ассистента → список множеств фраз последних звонков (в памяти воркера)
PHRASE_MEMORY_CALLS = 20


def _norm_phrases(texts) -> set:
    out = set()
    for t in texts or []:
        for s in _SENT_SPLIT.split(" ".join(str(t).split())):
            words = re.findall(r"\w+", s.lower())
            if len(words) >= 5:
                out.add(" ".join(words))
    return out


def repeated_from_past_calls(key, assistant_texts) -> list:
    """
    Фразы этого звонка, которые агент уже говорил в прошлых звонках того же ассистента (шаблонная речь).
    Помнит последние PHRASE_MEMORY_CALLS звонков в памяти воркера; сам звонок запоминает.
    Приветствие (первую реплику) вызывающий не передаёт — оно одинаковое по определению.
    """
    if not key:
        return []
    phrases = _norm_phrases(assistant_texts)
    past = _PHRASE_MEMORY.setdefault(str(key), [])
    seen = set().union(*past) if past else set()
    repeated = sorted(p for p in phrases if p in seen)
    past.append(phrases)
    del past[:-PHRASE_MEMORY_CALLS]
    return repeated
