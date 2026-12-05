"""
База знаний агента v2 (ветка 1410-kb-v2): сборка знаний в промпт и поиск.

Главное правило — **самый быстрый поиск тот, которого нет**. По логу звонка
владельца один вызов функции стоит ~4 секунды (голосовая модель идёт в
делегирующий бэкенд), а средняя задержка ответа и без функций 6,6 с. Поэтому
знания доходят до агента тремя слоями, от бесплатного к дорогому:

  1. ПРОМПТ (0 мс). Пары «вопрос — ответ» и короткие секции вшиваются в
     system prompt при старте сессии. Агент отвечает сразу, функция не
     вызывается вообще. Сюда попадает то, что спрашивают постоянно: цены,
     адрес, часы работы, условия.
  2. POSTGRES (единицы мс). Если в промпте ответа нет — ищем по заголовкам,
     ключевым словам и тексту записей обычным SQL. Без эмбеддингов, без
     сети. Сюда же каталог товаров: по цене и модели точное совпадение
     работает лучше векторов.
  3. PINECONE (сотни мс + эмбеддинг). Только документы (PDF/DOCX/XLSX), где
     ответ лежит внутри длинного текста. Единственный слой, который платит
     задержкой, — и он же самый редкий.

Нижние слои вызываются, только если верхние молчат, поэтому обычный вопрос
клиента до Pinecone вообще не доходит.
"""

import asyncio
import os
import re
from datetime import datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import Text, and_, cast, func, or_

from backend.core.logging import get_logger
from backend.models.agent_knowledge import (
    KB_PROMPT_CHAR_BUDGET, KB_PROMPT_MAX_QA, AgentKnowledgeEntry, AgentKnowledgeGap,
)

logger = get_logger(__name__)

# Короткая секция целиком влезает в промпт; длинная идёт туда одним
# заголовком, а тело достаётся поиском.
SECTION_PROMPT_MAX_CHARS = 900

# Ниже этой близости кусок документа считаем мусором и не отдаём агенту.
# Раньше Pinecone всегда возвращал три куска, даже нерелевантных, и агент
# придумывал ответ по ним.
KB_MIN_SCORE = 0.3

# Жёсткий потолок на слой Pinecone (эмбеддинг + запрос к индексу). Без него
# повисший/медленный OpenAI или Pinecone висит неограниченно: на звонке
# 16.10.2026 это выглядело как «агент замолчал и не ответил за 2+ минуты» —
# function_call от GPT-Live не возвращался вообще, потому что исполнение
# функции само не возвращалось. Таймаут не чинит причину (см. pinecone_service),
# но гарантирует, что при сбое агент услышит «не нашлось» за разумное время,
# а не замолчит навсегда.
DOCS_SEARCH_TIMEOUT = 4.0

# Слова, которые ничего не дают поиску (встречаются в любом вопросе).
_STOP_WORDS = {
    "и", "а", "в", "на", "с", "по", "за", "у", "к", "о", "об", "от", "до", "из",
    "для", "же", "ли", "не", "но", "что", "как", "это", "вы", "мы", "вас", "нам",
    "есть", "быть", "мне", "там", "тут", "ещё", "еще", "или", "да", "нет",
    "скажите", "подскажите", "пожалуйста", "хочу", "можно", "какой", "какая",
    "какие", "сколько", "где", "когда", "почему",
}

_WORD_RE = re.compile(r"[\w\-]{2,}", re.UNICODE)


# Как произносить валюту. Код «KGS» голосовая модель читает по буквам
# («кей-джи-эс»), поэтому в прайс и в ответы инструментов идёт слово.
_CURRENCY_WORDS = {"KGS": "сом", "RUB": "руб.", "USD": "долл.", "EUR": "евро", "KZT": "тенге"}


def normalize(text: str) -> str:
    return " ".join((text or "").lower().split())


def format_price_range(row) -> str:
    """Цена позиции/услуги словами модели: «1 500 сом» или «1 500–2 500 сом» (у услуг салона бывает «до»)."""
    price, to = getattr(row, "price", None), getattr(row, "price_to", None)
    if price is not None and to is not None and to > price:
        return f"{format_price(price, row.currency).rsplit(' ', 1)[0]}–{format_price(to, row.currency)}"
    return format_price(price, getattr(row, "currency", None))


def format_price(price, currency: Optional[str] = None) -> str:
    """
    Цена в виде, который модель произнесёт правильно: «84 990 сом».

    Разряды разделяем пробелом — иначе «84990» читается как «восемьдесят
    четыре тысячи девятьсот девяносто» через запинку, а то и по цифрам.
    """
    if price is None:
        return "цена по запросу"
    code = (currency or "KGS").upper()
    word = _CURRENCY_WORDS.get(code, code)
    whole = f"{price:,.0f}".replace(",", " ") if abs(price - round(price)) < 0.005 else f"{price:,.2f}".replace(",", " ")
    return f"{whole} {word}"


def keywords_of(query: str, limit: int = 6) -> List[str]:
    """Значимые слова запроса: по ним ищем в Postgres."""
    words = [w.lower() for w in _WORD_RE.findall(query or "")]
    out = [w for w in words if w not in _STOP_WORDS]
    # Длинные слова информативнее — их вперёд.
    out.sort(key=len, reverse=True)
    return out[:limit]


# ----------------------------------------------------------------------------
# ПОИСК, УСТОЙЧИВЫЙ К ОКОНЧАНИЯМ И СИНОНИМАМ (ветка 2510-voice-live)
# ----------------------------------------------------------------------------
# Звонок 21.10.2026: клиент спрашивал про «тестовую сим-карту», в базе это есть, а агент
# отвечал «нет». Прежний поиск искал подстроку целого слова: «тестовая» не находила
# «тестовый», «подключения» — «подключение», «симка» — «сим-карту». К тому же в
# Postgres уходили только 4 самых длинных слова запроса — а длинные слова как раз
# чаще всего склоняются. Теперь: основа слова = его начало (подходит и русскому, и
# кыргызскому — оба меняют слово с конца), совпадение только с начала слова, синонимы
# из словаря ниже, учитываются ВСЕ значимые слова запроса.

def stem(word: str) -> str:
    """Основа слова: его начало. «подключения» / «подключить» → «подкл», «цена» / «цены» → «цен»."""
    w = (word or "").lower().replace("ё", "е").strip("-")
    n = len(w)
    if n <= 3:
        return w
    if n == 4:
        return w[:3]
    if n <= 6:
        return w[:4]
    return w[:5]


_SYNONYM_GROUPS = [
    ["сим", "симка", "симки", "сим-карта", "сим-карты", "симкарта", "sim", "simka", "sim-карта", "esim"],
    ["кп", "коммерческое", "коммерческий", "предложение", "предложения", "kp"],
    ["цена", "цены", "цену", "стоимость", "стоимости", "тариф", "тарифы", "прайс", "расценки", "стоит",
     "оплата", "платить"],
    ["тест", "тестовый", "тестовая", "тестирование", "пробный", "пробная", "демо", "демонстрация", "trial",
     "бесплатный", "бесплатно"],
    ["каталог", "ассортимент", "товар", "товары", "продукция", "номенклатура", "позиции"],
    ["договор", "контракт", "оферта", "соглашение"],
    ["whatsapp", "ватсап", "вотсап", "ватсапп", "вацап", "воцап", "вотсапп"],
    ["telegram", "телеграм", "телеграмм", "телега", "тг"],
    ["instagram", "инстаграм", "инста", "инстаграмм"],
    ["подключение", "подключить", "подключиться", "подключаться", "регистрация", "зарегистрироваться",
     "запуск", "запустить", "начать", "старт"],
    ["документ", "документы", "бумаги", "справки", "реквизиты"],
    ["менеджер", "специалист", "оператор", "человек", "живой"],
    ["звонок", "звонки", "звонить", "позвонить", "обзвон", "телефония"],
    # Автотовары (10.11.2026, клиент — автозапчасти): клиенты пишут марку и кириллицей, и латиницей,
    # а в каталоге обычно латиница. Только марки и частые модели — короткие основы вроде «мати» (Matiz)
    # не берём: они цепляли бы «материал».
    ["toyota", "тойота", "таета", "тоета"], ["lexus", "лексус"], ["honda", "хонда"], ["nissan", "ниссан", "нисан"],
    ["mazda", "мазда"], ["subaru", "субару"], ["mitsubishi", "митсубиси", "мицубиси", "митсубиши"],
    ["hyundai", "хендай", "хундай", "хюндай", "хендэ", "хёндэ"], ["kia", "киа"], ["daewoo", "дэу", "деу"],
    ["chevrolet", "шевроле", "шевролет"], ["mercedes", "мерседес", "benz", "бенц"], ["bmw", "бмв"],
    ["audi", "ауди"], ["volkswagen", "фольксваген", "vw"], ["lada", "лада", "ваз"],
    ["camry", "камри"], ["corolla", "королла"], ["prius", "приус"], ["sonata", "соната"], ["elantra", "элантра"],
    ["nexia", "нексия"], ["gentra", "джентра"],
    ["амортизатор", "амортизаторы", "стойка", "стойки"],
]

_SYN_INDEX: Dict[str, frozenset] = {}
for _group in _SYNONYM_GROUPS:
    _stems = frozenset(stem(_w) for _w in _group)
    for _st in _stems:
        _SYN_INDEX[_st] = _SYN_INDEX.get(_st, frozenset()) | _stems

MAX_QUERY_TERMS = 10
MAX_SQL_ALTS = 40


# Кириллица → латиница (05.12.2026, звонок d639b60a): в меню «Coca-Cola 1 л», «Fanta», «Pepsi», «Sprite», а клиент и
# модель говорят «кола», «фанта», «пепси» — поиск не находил, агент отвечал «колы нет». К основе кириллического слова
# добавляем основу его латинского написания (и вариант с «c» вместо «k»: кола → kol / col).
_TO_LATIN = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh", "з": "z", "и": "i", "й": "i",
    "к": "k", "л": "l", "м": "m", "н": "n", "ң": "n", "о": "o", "ө": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ү": "u", "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "sh", "ъ": "", "ы": "y", "ь": "",
    "э": "e", "ю": "yu", "я": "ya",
})
_CYR_RE = re.compile(r"[а-яёңөү]")


def latin_stems(word: str) -> frozenset:
    """Основы латинского написания кириллического слова: «кола» → {kol, col}, «фанта» → {fant}."""
    w = (word or "").lower()
    if not _CYR_RE.search(w):
        return frozenset()
    lat = w.translate(_TO_LATIN)
    out = set()
    for v in (lat, lat.replace("k", "c")):
        st = stem(v)
        if len(st) >= 3 and not _CYR_RE.search(st):
            out.add(st)
    return frozenset(out)


def query_terms(query: str, limit: int = MAX_QUERY_TERMS) -> List[frozenset]:
    """
    Значимые слова запроса, каждое — набор допустимых основ (само слово + синонимы).
    Длинный запрос модели («Условия подключения к Voksy AI: какие документы нужны…»)
    даёт до 10 слов, а не 4: поиск не должен терять слова из конца фразы.
    """
    seen = set()
    terms: List[frozenset] = []
    words = [w.lower() for w in _WORD_RE.findall(query or "")]
    for w in sorted((x for x in words if x not in _STOP_WORDS), key=len, reverse=True):
        st = stem(w)
        if not st or st in seen:
            continue
        seen.add(st)
        terms.append(_SYN_INDEX.get(st, frozenset()) | {st} | latin_stems(w))
        if len(terms) >= limit:
            break
    return terms


def _term_regexes(terms: List[frozenset]) -> list:
    return [re.compile(r"(?<!\w)(?:" + "|".join(re.escape(a) for a in sorted(alts, key=len, reverse=True)) + ")")
            for alts in terms]


def attributes_text(attrs) -> str:
    """Характеристики позиции одной строкой (служебные ключи «_…» не в счёт): «Марка: Toyota; Артикул: …»."""
    if not isinstance(attrs, dict):
        return ""
    return "; ".join(f"{k}: {v}" for k, v in attrs.items() if not str(k).startswith("_") and v not in (None, ""))


_COMPACT_RE = re.compile(r"[\W_]+", re.UNICODE)


def compact(text: str) -> str:
    """Без пробелов, дефисов и знаков: «90915-YZZE1», «90915 yzze1» и «90915YZZE1» совпадают."""
    return _COMPACT_RE.sub("", (text or "").lower().replace("ё", "е"))


def article_tokens(query: str) -> List[str]:
    """Слова запроса, похожие на артикул или номер детали: есть цифра, длина без знаков от 5."""
    out = []
    # Весь короткий запрос целиком: «90915 yzze1» написали через пробел — это один артикул
    whole = compact(query)
    if 5 <= len(whole) <= 24 and any(ch.isdigit() for ch in whole) and len((query or "").split()) <= 3:
        out.append(whole)
    for w in re.findall(r"[\w\-./]{4,}", query or ""):
        c = compact(w)
        if len(c) >= 5 and any(ch.isdigit() for ch in c) and c not in out:
            out.append(c)
    return out[:3]


def catalog_tags_text(row) -> str:
    """Коллекция и размеры позиции — для поиска весят как ключевые слова («женская норка 46»)."""
    parts = []
    col = getattr(row, "collection", None)
    if col:
        parts.append(str(col))
    sizes = getattr(row, "sizes", None)
    if isinstance(sizes, list) and sizes:
        parts.append("размер " + " ".join(str(x) for x in sizes))
    colors = [v.get("color") for v in (getattr(row, "variants", None) or []) if isinstance(v, dict) and v.get("color")]
    if colors:
        parts.append(" ".join(dict.fromkeys(colors)))
    return " ".join(parts)


def _size_norm(value) -> str:
    return re.sub(r"[^0-9a-zа-яё]+", "", str(value or "").lower().replace("ё", "е"))


def _has_size(row, size: str) -> bool:
    want = _size_norm(size)
    if not want:
        return True
    # Остаток по размерам: размер «есть», только если его ещё не раскупили
    from backend.services.catalog_service import size_available
    by_variant = size_available(row, want, _size_norm)
    if by_variant is not None:
        return by_variant
    sizes = getattr(row, "sizes", None)
    if isinstance(sizes, list) and sizes:
        return any(_size_norm(x) == want for x in sizes)
    # Размеры могли записать характеристикой («Размер: 42–48») — ищем там
    attrs = getattr(row, "attributes", None) or {}
    for k, v in (attrs.items() if isinstance(attrs, dict) else []):
        if "размер" in str(k).lower() or "size" in str(k).lower():
            vals = [_size_norm(x) for x in re.split(r"[,;/\s]+", str(v))]
            if want in vals:
                return True
            nums = re.findall(r"\d+", str(v))
            if len(nums) == 2 and want.isdigit() and int(nums[0]) <= int(want) <= int(nums[1]):
                return True
    return False


def _rank_row(row, rxs: list, query_norm: str, articles: Optional[List[str]] = None):
    """(оценка, сколько слов запроса нашлось, было ли попадание в заголовок/ключевые слова)."""
    title = (row.title or "").lower()
    # Характеристики (марка, модель, артикул) весят как ключевые слова: по ним клиент и ищет
    keywords = ((row.keywords or "") + " " + attributes_text(getattr(row, "attributes", None))
                + " " + catalog_tags_text(row)).lower()
    body = (row.body or "").lower()
    score, matched, strong = 0.0, 0, False
    for rx in rxs:
        hit = False
        if rx.search(title):
            score += 3.0
            hit = strong = True
        if rx.search(keywords):
            score += 2.0
            hit = strong = True
        n = len(rx.findall(body))
        if n:
            score += 1.0 + min(n - 1, 2) * 0.25
            hit = True
        if hit:
            matched += 1
    if query_norm and query_norm in title:
        score += 10.0
        strong = True
    if query_norm and query_norm in keywords:
        score += 6.0
        strong = True
    if articles:
        flat = compact(title + " " + keywords + " " + body)
        for a in articles:
            if a in flat:
                score += 12.0      # точный артикул — главнее любых совпадений по словам
                strong = True
                matched += 1
    if rxs:
        # Запись, в которой нашлись почти все слова запроса, важнее той, где одно
        score *= 0.6 + matched / len(rxs)
    if getattr(row, "kind", None) == "qa":
        score *= 1.2  # вопрос-ответ — готовая формулировка, её выдаём охотнее
    return score, matched, strong


def rank_entries(rows: list, query: str, limit: int = 4):
    """
    Ранжирование записей под запрос. Возвращает (записи, качество):
    «ok» — есть уверенные совпадения (слово в заголовке/ключевых словах или ≥2 слов запроса),
    «weak» — только одиночное упоминание в тексте (идём дальше, в документы),
    «none» — не нашлось.
    """
    terms = query_terms(query)
    query_norm = normalize(query)
    if not terms:
        return [], "none"
    rxs = _term_regexes(terms)
    ranked = []
    for row in rows:
        score, matched, strong = _rank_row(row, rxs, query_norm)
        if score > 0:
            ranked.append((score, matched, strong, row))
    ranked.sort(key=lambda x: x[0], reverse=True)
    good = [(sc, r) for sc, m, st, r in ranked if st or m >= 2]
    if good:
        # Хвост, который набрал меньше трети очков лучшей записи, — шум: голосу его не отдаём
        cutoff = good[0][0] * 0.35
        return [r for sc, r in good if sc >= cutoff][:limit], "ok"
    if ranked:
        return [r for _, _, _, r in ranked[:2]], "weak"
    return [], "none"


def _alt_patterns(alts, with_attributes: bool = False) -> list:
    patterns = []
    for a in alts:
        like = f"%{a}%"
        patterns += [
            AgentKnowledgeEntry.title.ilike(like),
            AgentKnowledgeEntry.keywords.ilike(like),
            AgentKnowledgeEntry.body.ilike(like),
        ]
        if with_attributes:
            # Марка, модель, артикул из колонок таблицы лежат в attributes (JSONB) — ищем и там
            patterns.append(cast(AgentKnowledgeEntry.attributes, Text).ilike(like))
            # Коллекция и размеры позиции каталога
            patterns.append(AgentKnowledgeEntry.collection.ilike(like))
            patterns.append(cast(AgentKnowledgeEntry.sizes, Text).ilike(like))
    return patterns


# Быстрый ответ на звонке (10.11.2026, звонок af6e4d6a: поиск 2,5 с и 1,3 с). Гибридный поиск ждал векторную
# часть, даже когда по словам уже нашёлся точный ответ. На звонке каждая секунда слышна, поэтому при УВЕРЕННОМ
# совпадении по словам ждём векторы не дольше FAST_VECTOR_GRACE и отвечаем. Неуверенное — ждём, как раньше.
FAST_VECTOR_GRACE = float(os.getenv("KB_FAST_VECTOR_GRACE", "0.25"))
FAST_CHANNELS = ("call",)


def keyword_confident(rows: list, query: str) -> bool:
    """
    Совпадение по словам надёжно без векторов: у первой записи слово в заголовке или ключевых словах, нашлась
    бо́льшая часть слов запроса (или весь вопрос целиком), и она заметно лучше второй — иначе это не уверенность.
    """
    if not rows:
        return False
    terms = query_terms(query)
    if not terms:
        return False
    rxs = _term_regexes(terms)
    query_norm = normalize(query)
    s1, m1, strong1 = _rank_row(rows[0], rxs, query_norm)
    if not strong1:
        return False
    exact = bool(query_norm) and (query_norm in (rows[0].title or "").lower()
                                  or query_norm in (rows[0].keywords or "").lower())
    need = 2 if len(terms) <= 3 else max(3, (len(terms) + 1) // 2)
    if not exact and m1 < need:
        return False
    if len(rows) > 1:
        s2, m2, _ = _rank_row(rows[1], rxs, query_norm)
        if not exact and s1 < s2 * 1.25 and m1 <= m2:
            return False   # две записи почти равны — пусть рассудит поиск по смыслу
    return True


def _candidate_filter(terms: List[frozenset], with_attributes: bool = False):
    """SQL-условие «в записи есть хоть одна основа любого слова запроса» (подстрока; точнее отберёт rank)."""
    alts = sorted({a for t in terms for a in t if len(a) >= 2}, key=len, reverse=True)[:MAX_SQL_ALTS]
    patterns = _alt_patterns(alts, with_attributes)
    return or_(*patterns) if patterns else None


def _all_terms_filter(terms: List[frozenset]):
    """Строгий отбор каталога: в позиции есть КАЖДОЕ значимое слово запроса (или его синоним)."""
    conds = []
    for t in terms:
        alts = [a for a in t if len(a) >= 3]
        if alts:
            conds.append(or_(*_alt_patterns(alts, with_attributes=True)))
    return and_(*conds) if len(conds) >= 2 else None


def _article_filter(db, articles: List[str]):
    """Артикул в любом написании (Postgres: сравнение без пробелов, дефисов и знаков)."""
    if not articles or db is None:
        return None
    try:
        if db.get_bind().dialect.name != "postgresql":
            return None
    except Exception:
        return None
    blob = func.lower(func.coalesce(AgentKnowledgeEntry.title, "") + " " + func.coalesce(AgentKnowledgeEntry.keywords, "")
                      + " " + func.coalesce(cast(AgentKnowledgeEntry.attributes, Text), "") + " "
                      + func.coalesce(AgentKnowledgeEntry.body, ""))
    flat = func.regexp_replace(blob, r"[^0-9a-zа-яё]+", "", "g")
    return or_(*[flat.like(f"%{a}%") for a in articles])


# ============================================================================
# СЛОЙ 1: ЗНАНИЯ В ПРОМПТЕ
# ============================================================================

def build_prompt_block(db, agent_config_id, budget: int = KB_PROMPT_CHAR_BUDGET) -> str:
    """
    Блок знаний для system prompt: пары «вопрос — ответ» и короткие секции.

    Укладывается в бюджет символов: сначала вопрос-ответ (их спрашивают чаще
    всего), потом секции по порядку. Что не влезло — упоминается заголовком,
    чтобы агент знал, что это у него есть, и мог достать поиском.
    """
    rows = (
        db.query(AgentKnowledgeEntry)
        .filter(
            AgentKnowledgeEntry.agent_config_id == agent_config_id,
            AgentKnowledgeEntry.is_active.is_(True),
            AgentKnowledgeEntry.in_prompt.is_(True),
            AgentKnowledgeEntry.kind.in_(("qa", "section")),
        )
        .order_by(AgentKnowledgeEntry.kind.desc(),  # qa раньше section
                  AgentKnowledgeEntry.position.asc(),
                  AgentKnowledgeEntry.created_at.asc())
        .all()
    )
    if not rows:
        return ""

    qa_lines: List[str] = []
    section_lines: List[str] = []
    deferred: List[str] = []          # заголовки того, что не влезло
    used = 0
    qa_count = 0

    for row in rows:
        title = (row.title or "").strip()
        body = (row.body or "").strip()
        if not title and not body:
            continue

        if row.kind == "qa":
            if qa_count >= KB_PROMPT_MAX_QA:
                deferred.append(title or body[:60])
                continue
            piece = f"В: {title}\nО: {body}"
        else:
            if len(body) > SECTION_PROMPT_MAX_CHARS:
                deferred.append(title)
                continue
            piece = f"## {title}\n{body}" if title else body

        if used + len(piece) > budget:
            deferred.append(title or body[:60])
            continue

        used += len(piece)
        if row.kind == "qa":
            qa_lines.append(piece)
            qa_count += 1
        else:
            section_lines.append(piece)

    if not qa_lines and not section_lines and not deferred:
        return ""

    parts = ["\n\n# ЗНАНИЯ О КОМПАНИИ (отвечай сразу, не вызывая поиск)"]
    if qa_lines:
        parts.append("\n## Частые вопросы и готовые ответы\n" + "\n\n".join(qa_lines))
    if section_lines:
        parts.append("\n" + "\n\n".join(section_lines))
    if deferred:
        titles = ", ".join(f"«{t}»" for t in deferred[:15] if t)
        if titles:
            parts.append(
                "\n## Есть ещё в базе (достань инструментом search_knowledge_base)\n"
                + titles
            )
    parts.append(
        "\nОтвечай по этим данным сразу — это самый быстрый путь. Поиск вызывай "
        "только если ответа здесь нет. Если его нет и в поиске — честно скажи, "
        "что уточнишь у специалиста, и не выдумывай."
    )
    return "\n".join(parts)


# ============================================================================
# СЛОЙ 2: БЫСТРЫЙ ПОИСК В POSTGRES
# ============================================================================

def search_entries_ranked(
    db,
    agent_config_id,
    query: str,
    kinds: Optional[tuple] = None,
    limit: int = 4,
):
    """Быстрый поиск по записям базы (без эмбеддингов). Возвращает (записи, качество: ok/weak/none)."""
    terms = query_terms(query)
    if not terms:
        return [], "none"

    q = db.query(AgentKnowledgeEntry).filter(
        AgentKnowledgeEntry.agent_config_id == agent_config_id,
        AgentKnowledgeEntry.is_active.is_(True),
    )
    if kinds:
        q = q.filter(AgentKnowledgeEntry.kind.in_(kinds))
    cond = _candidate_filter(terms)
    if cond is not None:
        q = q.filter(cond)

    # Кандидатов отбирает SQL по подстроке основы, точно ранжирует Python: база одного
    # агента — сотни строк, это дешевле и гибче, чем SQL-рейтинг.
    return rank_entries(q.limit(200).all(), query, limit)


def search_entries(
    db,
    agent_config_id,
    query: str,
    kinds: Optional[tuple] = None,
    limit: int = 4,
) -> List[AgentKnowledgeEntry]:
    """Записи базы под запрос (совместимая обёртка: только список)."""
    rows, _ = search_entries_ranked(db, agent_config_id, query, kinds, limit)
    return rows


def search_products(
    db,
    agent_config_id,
    query: str = "",
    max_price: Optional[float] = None,
    min_price: Optional[float] = None,
    limit: int = 5,
    collection: Optional[str] = None,
    size: Optional[str] = None,
    in_stock_only: bool = False,
) -> List[AgentKnowledgeEntry]:
    """
    Каталог: подбор позиций. Цена фильтруется в SQL — по числам векторный
    поиск врёт («до 20 000» он не понимает), а SQL отвечает точно.
    collection — коллекция («женская»: подстрока, без регистра), size — размер
    из списка размеров позиции, in_stock_only — только то, что есть.
    """
    q = db.query(AgentKnowledgeEntry).filter(
        AgentKnowledgeEntry.agent_config_id == agent_config_id,
        AgentKnowledgeEntry.kind == "product",
        AgentKnowledgeEntry.is_active.is_(True),
    )
    # 0 — «без границы» (модель заполняет пустые поля нулями, см. answer_products._num)
    if max_price is not None and max_price > 0:
        q = q.filter(AgentKnowledgeEntry.price <= max_price)
    if min_price is not None and min_price > 0:
        q = q.filter(AgentKnowledgeEntry.price >= min_price)
    col = " ".join(str(collection or "").split())
    if col:
        # «женская» найдёт «Женская коллекция», «Женская / Зима»; основа слова — без окончания
        stem_col = stem(normalize(col).split()[0]) if normalize(col) else col.lower()
        q = q.filter(AgentKnowledgeEntry.collection.ilike(f"%{stem_col or col}%"))
    if in_stock_only:
        q = q.filter(AgentKnowledgeEntry.in_stock.is_(True))

    def _sized(rows):
        return [r for r in rows if _has_size(r, size)] if size else rows

    terms = query_terms(query)
    articles = article_tokens(query)
    if not terms and not articles:
        rows = _sized(q.limit(500 if size else 200).all())
        rows.sort(key=lambda r: (not r.in_stock, r.price if r.price is not None else 0))
        return rows[:limit]

    # Каталог в тысячи позиций (автозапчасти, 10.11.2026): широкий отбор «хоть одно слово» по основам вроде
    # «филь» или «toyo» даёт тысячи строк, а ранжировать успевали первые 200 — нужная позиция могла не попасть.
    # Поэтому: точный артикул → все слова запроса → хоть одно слово; кандидаты складываются по порядку.
    rows: List[AgentKnowledgeEntry] = []
    seen_ids = set()
    stages = [_article_filter(db, articles), _all_terms_filter(terms) if terms else None,
              _candidate_filter(terms, with_attributes=True) if terms else None]
    for cond in stages:
        if cond is None or len(rows) >= 200:
            continue
        try:
            found = q.filter(cond).limit(200).all()
        except Exception as e:      # непохожая БД / выражение — без этого слоя, поиск не падает
            logger.info(f"[KB] слой поиска каталога пропущен: {e}")
            try:
                db.rollback()
            except Exception:
                pass
            continue
        for r in found:
            if r.id not in seen_ids:
                seen_ids.add(r.id)
                rows.append(r)
    rows = _sized(rows)
    rxs = _term_regexes(terms)
    query_norm = normalize(query)
    scored = [(r, _rank_row(r, rxs, query_norm, articles)[0]) for r in rows]
    scored = [(r, sc) for r, sc in scored if sc > 0]
    # При равных очках выше то, что можно сразу показать и продать: в наличии и с фото
    scored.sort(key=lambda pair: (round(pair[1], 3), bool(pair[0].in_stock), bool(pair[0].media_file_ids)),
                reverse=True)
    return [r for r, _ in scored[:limit]]


def mark_hits(db, rows: List[AgentKnowledgeEntry]) -> None:
    """Отметить, что знание пригодилось — владелец видит, что реально работает."""
    now = datetime.utcnow()
    for row in rows:
        row.hit_count = (row.hit_count or 0) + 1
        row.last_hit_at = now


def record_gap(db, agent_config_id, query: str, channel: Optional[str] = None) -> None:
    """
    Запомнить вопрос, на который ответа не нашлось. Повторы складываем в одну
    строку: владельцу нужен список «что чаще всего спрашивают мимо базы».
    """
    query = (query or "").strip()[:500]
    if not query:
        return
    norm = normalize(query)[:500]
    try:
        row = (
            db.query(AgentKnowledgeGap)
            .filter(AgentKnowledgeGap.agent_config_id == agent_config_id,
                    AgentKnowledgeGap.query_norm == norm)
            .first()
        )
        if row is None:
            db.add(AgentKnowledgeGap(
                agent_config_id=agent_config_id, query=query, query_norm=norm,
                channel=channel,
            ))
        else:
            row.ask_count = (row.ask_count or 0) + 1
            row.last_asked_at = datetime.utcnow()
            row.resolved = False
            if channel:
                row.channel = channel
    except Exception as e:
        # Статистика не должна ронять ответ клиенту.
        logger.warning(f"[KB] пробел не записан: {e}")


# ============================================================================
# ОТВЕТ ПО БАЗЕ: СЛОИ ЦЕЛИКОМ (одна реализация на чат и на звонок)
# ============================================================================

def _answer_from_entries(db, agent_config_id, query: str, top_k: int) -> Optional[Dict[str, Any]]:
    """
    Слой Postgres: готовый ответ по записям базы или None, если не нашлось.
    Синхронный — вызывается через asyncio.to_thread, чтобы на звонке не
    задерживать звук (сетевой задержки здесь нет, но commit может ждать диск).
    """
    rows, quality = search_entries_ranked(db, agent_config_id, query, limit=top_k)
    if not rows:
        return None
    mark_hits(db, rows)
    try:
        db.commit()
    except Exception:
        db.rollback()
    out = {
        "ok": True, "query": query, "source": "knowledge_base",
        "total": len(rows),
        "results": [entry_for_agent(r) for r in rows],
    }
    if quality == "weak":
        out["weak"] = True
        out["note"] = ("Совпадение неточное — слова запроса встретились только вскользь. Проверь, что это "
                       "действительно про вопрос клиента, иначе скажи, что уточнишь.")
    return out


async def _answer_from_documents(namespace: str, query: str, top_k: int) -> Optional[Dict[str, Any]]:
    """
    Слой Pinecone: ответ по документам или None. Единственный слой, который
    платит сетью и эмбеддингом, поэтому зовётся последним.

    Обёрнут в asyncio.wait_for(DOCS_SEARCH_TIMEOUT): PineconeService.search
    теперь сам уходит в поток (см. pinecone_service.py — раньше эмбеддинг и
    запрос к индексу были синхронными HTTP-вызовами ПРЯМО в event loop и
    останавливали звук у всех звонков на этом воркере, а не только у этого),
    но сеть всё равно может зависнуть или отвечать очень долго — таймаут не
    даёт этому растянуться на минуты.
    """
    api_key = os.environ.get("OPENAI_API_KEY")
    if not namespace or not api_key:
        return None
    from backend.services.pinecone_service import PineconeService
    try:
        matches = await asyncio.wait_for(
            PineconeService.search(
                query=query, namespace=namespace, api_key=api_key, top_k=top_k,
            ),
            timeout=DOCS_SEARCH_TIMEOUT,
        )
    except asyncio.TimeoutError:
        logger.warning(f"[KB] поиск по документам не ответил за {DOCS_SEARCH_TIMEOUT}с "
                       f"(namespace={namespace}) — считаем, что не нашлось")
        return None
    except Exception as e:
        logger.error(f"[KB] поиск по документам не удался: {e}", exc_info=True)
        return {"ok": False, "error": f"Ошибка поиска: {e}"}
    results = [
        {"text": m.get("text", ""), "score": m.get("score")}
        for m in matches if (m.get("score") or 0) >= KB_MIN_SCORE
    ]
    if not results:
        return None
    return {"ok": True, "query": query, "source": "documents",
            "total": len(results), "results": results}


async def _not_found(db, agent_config_id, query: str, channel: Optional[str]) -> Dict[str, Any]:
    """Ничего не нашлось: записать вопрос в пробелы базы и сказать агенту не выдумывать."""
    if agent_config_id:
        def _gap():
            record_gap(db, agent_config_id, query, channel)
            try:
                db.commit()
            except Exception:
                db.rollback()
        try:
            await asyncio.to_thread(_gap)
        except Exception as e:
            logger.warning(f"[KB] пробел не записан: {e}")
    return {
        "ok": True, "query": query, "total": 0, "results": [],
        "note": "В базе знаний ответа нет. Не выдумывай: скажи клиенту, что "
                "уточнишь у специалиста, и предложи записать его вопрос.",
    }


def _load_entries_by_ids(db, agent_config_id, ids: List[str]) -> Dict[str, AgentKnowledgeEntry]:
    """Активные записи агента по id (из векторного поиска). Чужие и выключенные отсеиваются."""
    from backend.services.agent_knowledge_vectors import _uuids

    uids = _uuids(ids)
    if not uids:
        return {}
    rows = (
        db.query(AgentKnowledgeEntry)
        .filter(AgentKnowledgeEntry.agent_config_id == agent_config_id,
                AgentKnowledgeEntry.is_active.is_(True),
                AgentKnowledgeEntry.id.in_(uids))
        .all()
    )
    return {str(r.id): r for r in rows}


async def _hybrid_answer(db, agent_config_id, kb_namespace: Optional[str], query: str,
                         top_k: int, channel: Optional[str]) -> Optional[Dict[str, Any]]:
    """
    Слова + смысл одновременно. Возвращает ответ (в том числе «не нашлось») или None, если
    векторный слой недоступен — тогда answer_query работает по-старому.

    1. Векторный поиск стартует сразу (эмбеддинг + два запроса к индексу параллельно).
    2. Пока он идёт, Postgres ищет по словам (миллисекунды).
    3. Списки сливаются (RRF): запись, найденная обоими способами, идёт первой.
    4. Куски файлов добавляются, только если они достаточно близки и записей мало.
    Ответ собирается из строк БАЗЫ, а не из текста векторов — правка записи видна сразу.
    """
    from backend.services import agent_knowledge_vectors as vectors

    vec_task = asyncio.create_task(vectors.search(query, kb_namespace, agent_config_id, top_k_entries=top_k * 2))
    try:
        kw_rows, kw_quality = await asyncio.to_thread(
            search_entries_ranked, db, agent_config_id, query, None, top_k * 2)
    except Exception as e:
        vec_task.cancel()
        raise e
    if channel in FAST_CHANNELS and kw_quality == "ok" and keyword_confident(kw_rows, query):
        try:
            vec = await asyncio.wait_for(asyncio.shield(vec_task), timeout=FAST_VECTOR_GRACE)
        except asyncio.TimeoutError:
            vec_task.cancel()
            return await _keyword_answer(db, kw_rows[:top_k], query)
    else:
        vec = await vec_task
    if vec is None:
        return None  # векторный слой не ответил — прежний путь
    vectors.spawn(vectors.maybe_backfill(agent_config_id))

    ordered = sorted((e for e in vec["entries"] if e["score"] >= vectors.ENTRY_MIN_SCORE),
                     key=lambda e: -e["score"])
    vec_ids = [e["entry_id"] for e in ordered]
    by_id = await asyncio.to_thread(_load_entries_by_ids, db, agent_config_id, vec_ids)
    vec_rows = [by_id[i] for i in vec_ids if i in by_id]

    strong_kw = kw_rows if kw_quality == "ok" else []
    keys = vectors.fuse_ranked([[str(r.id) for r in strong_kw], [str(r.id) for r in vec_rows]])
    pool = {str(r.id): r for r in list(kw_rows) + vec_rows}
    entries = [pool[k] for k in keys if k in pool][:top_k]
    if not entries and kw_quality == "weak":
        entries = list(kw_rows)[:2]  # только слабое совпадение по словам — лучше, чем ничего

    docs = [d for d in vec["docs"] if d["score"] >= KB_MIN_SCORE]
    if len(entries) >= 2:
        docs = [d for d in docs if d["score"] >= 0.5]  # записей хватает — файлы только очень близкие
    docs = docs[:2]

    logger.info(f"[KB] гибрид «{query[:60]}»: слова {len(strong_kw)}/{kw_quality}, смысл {len(vec_rows)}, "
                f"файлы {len(docs)}, итог {len(entries)}, вектор {vec.get('ms')} мс")

    if not entries and not docs:
        return await _not_found(db, agent_config_id, query, channel)

    if entries:
        def _hits():
            mark_hits(db, entries)
            try:
                db.commit()
            except Exception:
                db.rollback()
        await asyncio.to_thread(_hits)

    results: List[Dict[str, Any]] = [entry_for_agent(r) for r in entries]
    results += [{"text": d["text"], "score": round(d["score"], 3)} for d in docs]
    out: Dict[str, Any] = {
        "ok": True, "query": query, "source": "knowledge_base" if entries else "documents",
        "total": len(results), "results": results, "search": "hybrid", "vector_ms": vec.get("ms"),
    }
    if entries and kw_quality == "weak" and not vec_rows:
        out["weak"] = True
        out["note"] = ("Совпадение неточное — слова запроса встретились только вскользь. Проверь, что это "
                       "действительно про вопрос клиента, иначе скажи, что уточнишь.")
    return out


async def _keyword_answer(db, rows: list, query: str) -> Dict[str, Any]:
    """Ответ из записей, найденных по словам (уверенное совпадение на звонке — без ожидания векторов)."""
    def _hits():
        mark_hits(db, rows)
        try:
            db.commit()
        except Exception:
            db.rollback()
    await asyncio.to_thread(_hits)
    results = [entry_for_agent(r) for r in rows]
    logger.info(f"[KB] быстрый ответ по словам «{query[:60]}»: {len(results)} записей, векторы не ждали")
    return {"ok": True, "query": query, "source": "knowledge_base", "total": len(results),
            "results": results, "search": "keywords_fast"}


async def answer_query(db, agent_config_id, kb_namespace: Optional[str], query: str,
                       top_k: int = 4, channel: Optional[str] = None) -> Dict[str, Any]:
    """
    Ответ из базы знаний слоями: записи (Postgres) → документы (Pinecone).

    Одна реализация для всех каналов: оркестратор в чате и мессенджерах
    (services/agent_tools.py) и голосовой агент на звонке
    (backend/functions/search_knowledge_base.py). Раньше на звонке работал
    только search_pinecone — он искал по документам и не видел ни пар
    «вопрос — ответ», ни секций, ни каталога, из-за чего агент на звонке
    отправлял клиента «к специалисту» при заполненной базе.

    Не нашлось нигде — пишем вопрос в пробелы базы: владелец увидит, чего
    клиентам не хватает, и дополнит базу по фактам, а не по догадкам.
    """
    query = (query or "").strip()
    if not query:
        return {"ok": False, "error": "Пустой поисковый запрос"}

    # Гибридный поиск: по словам (Postgres) + по смыслу (Pinecone) одновременно. Любой сбой
    # векторного слоя → None → дальше идёт прежний путь без изменений (слова → файлы → пробел).
    if agent_config_id:
        from backend.services import agent_knowledge_vectors as vectors
        if vectors.enabled():
            try:
                hybrid = await _hybrid_answer(db, agent_config_id, kb_namespace, query, top_k, channel)
            except Exception as e:
                logger.warning(f"[KB] гибридный поиск упал, идём по-старому: {e}", exc_info=True)
                hybrid = None
            if hybrid is not None:
                return hybrid

    if agent_config_id:
        try:
            fast = await asyncio.to_thread(_answer_from_entries, db, agent_config_id, query, top_k)
        except Exception as e:
            logger.warning(f"[KB] быстрый поиск не сработал: {e}")
            fast = None
        # Уверенное совпадение отдаём сразу; слабое (слово встретилось вскользь) не должно
        # закрывать дорогу документам — сначала пробуем их.
        if fast and not fast.get("weak"):
            return fast

    docs = await _answer_from_documents(kb_namespace or "", query, top_k)
    if docs is not None:
        if fast:
            docs["related"] = fast["results"]
        return docs
    if fast:
        return fast

    return await _not_found(db, agent_config_id, query, channel)


async def answer_products(db, agent_config_id, query: str = "",
                          max_price: Optional[float] = None,
                          min_price: Optional[float] = None,
                          limit: int = 5, channel: Optional[str] = None,
                          collection: Optional[str] = None, size: Optional[str] = None,
                          in_stock_only: bool = False) -> Dict[str, Any]:
    """
    Подбор позиций каталога. Общая реализация для чата и звонка.

    Цена фильтруется в SQL: «наушники до 3000» — это число, а по числам
    векторный поиск врёт.
    """
    if not agent_config_id:
        return {"ok": False, "error": "Агент не определён"}

    def _num(value):
        # Модель присылает цену и строкой («30000»), и числом — SQL нужно число.
        # 0 и меньше = «без границы»: звонок d639b60a (05.12.2026) — бэкенд делегирования GPT-Live заполняет
        # каждое поле функции и шлёт max_price: 0, min_price: 0; фильтр «цена ≤ 0» отсекал всё меню, поиск
        # трижды ответил «позиций нет», агент придумал цены и тянул звонок. Бюджета «0 сом» не бывает.
        try:
            num = float(value) if value is not None and value != "" else None
        except (TypeError, ValueError):
            return None
        return num if num is not None and num > 0 else None

    lo, hi = _num(min_price), _num(max_price)

    def _work():
        rows = search_products(db, agent_config_id, query=query,
                               max_price=hi, min_price=lo,
                               limit=min(int(limit or 5), 10),
                               collection=collection, size=size, in_stock_only=bool(in_stock_only))
        if not rows and (collection or size):
            # Коллекцию модель могла назвать неточно — ищем по самому запросу (пустой запрос — по названию
            # коллекции как по словам). Размер не бросаем: позиция не того размера клиенту не подойдёт.
            rows = search_products(db, agent_config_id, query=(query or collection or ""),
                                   max_price=hi, min_price=lo, limit=min(int(limit or 5), 10),
                                   in_stock_only=bool(in_stock_only))
            rows = [r for r in rows if _has_size(r, size)] if size else rows
        if not rows:
            record_gap(db, agent_config_id, query, channel)
            try:
                db.commit()
            except Exception:
                db.rollback()
            return {"ok": True, "total": 0, "results": [],
                    "note": "Подходящих позиций в каталоге нет. Не придумывай товар — "
                            "предложи похожее из каталога или уточни запрос у клиента."}
        mark_hits(db, rows)
        try:
            db.commit()
        except Exception:
            db.rollback()
        return {"ok": True, "total": len(rows),
                "results": [entry_for_agent(r) for r in rows]}

    try:
        return await asyncio.to_thread(_work)
    except Exception as e:
        logger.error(f"[KB] подбор по каталогу не удался: {e}", exc_info=True)
        return {"ok": False, "error": f"Ошибка поиска: {e}"}


# ============================================================================
# ФОРМАТ ОТВЕТА ДЛЯ АГЕНТА
# ============================================================================

def entry_for_agent(row: AgentKnowledgeEntry) -> Dict[str, Any]:
    """
    Компактное представление записи. Короче — лучше: агент быстрее
    формулирует ответ, а на звонке это прямо влияет на задержку.
    """
    out: Dict[str, Any] = {"title": row.title, "text": row.body}
    if row.kind == "product":
        # id позиции — для send_product_card (карточка товара клиенту одним сообщением)
        out["product_id"] = str(row.id) if getattr(row, "id", None) else None
        if row.price is not None:
            out["price"] = format_price_range(row)
        # услуги салона (Voksy Beauty): длительность, предоплата, «записывает администратор»
        if getattr(row, "duration_min", None):
            out["duration_min"] = row.duration_min
        prepay = getattr(row, "prepay", None)
        if isinstance(prepay, dict) and prepay.get("value"):
            out["prepay"] = (f"{prepay['value']:g}%" if prepay.get("type") == "percent"
                             else format_price(prepay["value"], row.currency))
        if getattr(row, "online_booking", None) is False:
            out["booking"] = "записывает только администратор"
        attrs = row.attributes if isinstance(row.attributes, dict) else {}
        visible = {k: v for k, v in attrs.items() if not str(k).startswith("_") and v not in (None, "")}
        if visible:
            out["attributes"] = visible
        out["in_stock"] = bool(row.in_stock)
        if getattr(row, "collection", None):
            out["collection"] = row.collection
        from backend.services import catalog_service as _cat
        if getattr(row, "variants", None):
            out["sizes_in_stock"] = _cat.sizes_in_stock(row)
            out["stock_by_variant"] = _cat.variant_lines(row)
        elif getattr(row, "sizes", None):
            out["sizes"] = row.sizes
        if getattr(row, "stock_qty", None) is not None:
            out["stock_left"] = row.stock_qty     # сколько штук осталось
        old = getattr(row, "old_price", None)
        if old and row.price is not None and old > row.price:
            out["old_price"] = format_price(old, row.currency)   # цена до скидки
        media = row.media_file_ids or []
        if media:
            # Агент отправит это клиенту: whatsapp_send_file / telegram_send_file.
            out["media_file_ids"] = media
        elif attrs.get("_photo_url"):
            # Фото из колонки таблицы каталога — ссылкой (файла в библиотеке нет)
            out["photo_url"] = attrs["_photo_url"]
    return out
