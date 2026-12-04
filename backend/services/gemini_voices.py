"""
Голоса Gemini Live: 30 классических (в коде) + выбранные голоса библиотеки Gemini 4 Live (в БД).

Gemini 4 Live (`gemini-4-live`, 02.12.2026) принимает больше 2000 готовых голосов; у 3.8 Live — только 30
классических (Aoede, Kore, …). Карточка и агент хранят голос в колонке `live_voice` в нижнем регистре; здесь он
превращается в имя для `prebuiltVoiceConfig.voiceName` с правильным регистром.

Голоса библиотеки открывает владелец платформы скриптом `scripts/gemini_voices.py` (ищет, например, кыргызские
и русские голоса через `GET /v1beta/voices` и записывает выбранные в `gemini_library_voices`). Список читается из
БД не чаще раза в CACHE_SECONDS на воркер; ошибка БД = только классические голоса.

Голос библиотеки работает только на gemini-4-live: если звонок откатился на gemini-3.8-live, вместо него берётся
классический голос того же рода (`classic_for`).
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional

from backend.core.logging import get_logger
from backend.models.eleven_assistant import (GEMINI_LIVE_DEFAULT_VOICE, GEMINI_LIVE_VOICE_LABELS,
                                             GEMINI_LIVE_VOICES)

logger = get_logger(__name__)

CACHE_SECONDS = 60
VOICES_URL = "https://generativelanguage.googleapis.com/v1beta/voices"

CLASSIC_VOICES: List[str] = list(GEMINI_LIVE_VOICES)
_CLASSIC_LOWER = {v.lower(): v for v in CLASSIC_VOICES}
CLASSIC_FEMALE_DEFAULT = GEMINI_LIVE_DEFAULT_VOICE   # Aoede
CLASSIC_MALE_DEFAULT = "Orus"

LANGUAGE_TITLES = {"ky": "кыргызский", "ru": "русский", "kk": "казахский", "uz": "узбекский", "tg": "таджикский",
                   "tr": "турецкий", "en": "английский"}

# Голоса библиотеки, открытые по умолчанию (03.12.2026, владелец после проб `--sample`: тембр приятнее классических;
# проверяем звонками). Кыргызских и казахских в библиотеке нет — язык и акцент речи задаёт languageCode звонка,
# голос даёт тембр. Ставятся при старте, только если такой строки ещё нет: `--disable` их не воскрешает.
SEED_LIBRARY_VOICES = [
    {"voice_name": "ru-ru-podcaster-1", "title": "тёплый, вовлекающий", "gender": "f", "language_code": "ru-RU",
     "description": "Женский голос, около 32 лет, тёплый и вовлекающий"},
    {"voice_name": "ru-ru-concierge-1", "title": "спокойный, вежливый, чёткий", "gender": "m", "language_code": "ru-RU",
     "description": "Мужской голос, около 45 лет, спокойный, вежливый, чёткий"},
    {"voice_name": "tr-tr-tutor-1", "title": "энергичный, тёплый", "gender": "f", "language_code": "tr-TR",
     "description": "Женский голос, около 52 лет, энергичный и тёплый"},
    {"voice_name": "tr-tr-storyteller-1", "title": "низкий, бархатный", "gender": "m", "language_code": "tr-TR",
     "description": "Мужской голос, около 61 года, низкий, бархатный, рассказчик"},
]

_lock = threading.Lock()
_cache: Dict[str, Any] = {"at": 0.0, "voices": [], "classic": {}}


# ------------------------------------------------------------------ реестр
def _load() -> List[Dict[str, Any]]:
    from backend.db.session import SessionLocal
    from backend.models.gemini_voice import GeminiLibraryVoice
    db = SessionLocal()
    try:
        rows = (db.query(GeminiLibraryVoice).filter(GeminiLibraryVoice.active.is_(True))
                .order_by(GeminiLibraryVoice.id).all())
        return [{"name": r.voice_name, "title": r.title or "", "gender": (r.gender or "").lower()[:1],
                 "language_code": r.language_code or "", "accent": r.accent or "",
                 "description": r.description or "", "style": (getattr(r, "style", None) or "").lower()}
                for r in rows]
    finally:
        db.close()


def library_voices(force: bool = False) -> List[Dict[str, Any]]:
    """Голоса библиотеки, открытые владельцам (без классических)."""
    now = time.time()
    if not force and now - _cache["at"] < CACHE_SECONDS:
        return _cache["voices"]
    with _lock:
        if not force and time.time() - _cache["at"] < CACHE_SECONDS:
            return _cache["voices"]
        try:
            rows = _load()
            voices = [v for v in rows if v["name"].lower() not in _CLASSIC_LOWER]
            # строки с именем классического голоса задают ему только характер и подпись
            classic = {v["name"].lower(): v for v in rows if v["name"].lower() in _CLASSIC_LOWER}
        except Exception as e:  # нет таблицы / БД недоступна — только классические голоса
            logger.debug(f"[GEMINI-VOICES] load failed: {e}")
            voices = _cache["voices"] if _cache["at"] else []
            classic = _cache.get("classic", {}) if _cache["at"] else {}
        _cache.update(at=time.time(), voices=voices, classic=classic)
        return voices


def seed_library(db) -> int:
    """Поставить SEED_LIBRARY_VOICES, которых ещё нет (по имени, без учёта регистра). Сколько добавлено."""
    from backend.models.gemini_voice import GeminiLibraryVoice
    have = {(n or "").lower() for (n,) in db.query(GeminiLibraryVoice.voice_name).all()}
    added = 0
    for v in SEED_LIBRARY_VOICES:
        if v["voice_name"].lower() in have:
            continue
        db.add(GeminiLibraryVoice(active=True, **v))
        added += 1
    if added:
        db.commit()
        invalidate()
    return added


def set_cache(voices: List[Dict[str, Any]]) -> None:
    """Для тестов и скрипта: подставить список без БД (строки классических голосов — только характер и подпись)."""
    _cache.update(at=time.time() + 10 ** 9,
                  voices=[v for v in voices if v["name"].lower() not in _CLASSIC_LOWER],
                  classic={v["name"].lower(): v for v in voices if v["name"].lower() in _CLASSIC_LOWER})


def invalidate() -> None:
    _cache.update(at=0.0)


def _library_get(name: Optional[str]) -> Optional[Dict[str, Any]]:
    k = (name or "").strip().lower()
    if not k:
        return None
    for v in library_voices():
        if v["name"].lower() == k:
            return v
    return None


def all_voices() -> List[str]:
    """Классические + библиотека: список для кабинета и проверки выбора (имена с правильным регистром).
    Голоса библиотеки — первыми: их открывают ради языка (кыргызский, русский)."""
    return [v["name"] for v in library_voices()] + CLASSIC_VOICES


def is_voice(name: Optional[str]) -> bool:
    return resolve(name) is not None


def is_classic(name: Optional[str]) -> bool:
    return (name or "").strip().lower() in _CLASSIC_LOWER


def resolve(name: Optional[str]) -> Optional[str]:
    """Имя голоса с правильным регистром (в колонке оно в нижнем) или None, если такого голоса нет."""
    k = (name or "").strip().lower()
    if not k:
        return None
    if k in _CLASSIC_LOWER:
        return _CLASSIC_LOWER[k]
    v = _library_get(k)
    return v["name"] if v else None


def gender(name: Optional[str]) -> Optional[str]:
    """f | m | None — для грамматического рода агента в промпте."""
    k = (name or "").strip().lower()
    if k in _CLASSIC_LOWER:
        label = GEMINI_LIVE_VOICE_LABELS.get(_CLASSIC_LOWER[k], "")
        return "f" if label.startswith("жен") else ("m" if label.startswith("муж") else None)
    v = _library_get(k)
    return (v or {}).get("gender") or None


def classic_for(name: Optional[str]) -> str:
    """Классический голос вместо голоса библиотеки (для gemini-3.8-live): тот же, если он классический,
    иначе голос по умолчанию того же рода."""
    if is_classic(name):
        return _CLASSIC_LOWER[(name or "").strip().lower()]
    return CLASSIC_MALE_DEFAULT if gender(name) == "m" else CLASSIC_FEMALE_DEFAULT


def style_of(name: Optional[str]) -> str:
    """Характер голоса (ключ voice_styles.STYLES) или пусто: у голоса библиотеки — его строка, у классического —
    строка с его именем, если владелец платформы её завёл (`--add Aoede --style warm`)."""
    k = (name or "").strip().lower()
    if not k:
        return ""
    if k in _CLASSIC_LOWER:
        library_voices()
        row = (_cache.get("classic") or {}).get(k) or {}
    else:
        row = _library_get(k) or {}
    from backend.services import voice_styles
    style = (row.get("style") or "").strip().lower()
    return style if voice_styles.get(style) else ""


def _with_style(label: str, style: str) -> str:
    from backend.services import voice_styles
    t = voice_styles.title(style)
    return f"{t} · {label}" if t else label


def _label(v: Dict[str, Any]) -> str:
    parts = []
    g = v.get("gender")
    if g in ("f", "m"):
        parts.append("жен." if g == "f" else "муж.")
    lang = (v.get("language_code") or "").lower().split("-")[0]
    if lang:
        parts.append(LANGUAGE_TITLES.get(lang, lang))
    extra = (v.get("title") or v.get("accent") or v.get("description") or "").strip()
    if extra:
        parts.append(extra[:60])
    return ", ".join(parts) or "голос Gemini 4 Live"


def labels() -> Dict[str, str]:
    """Подписи для выбора голоса: классические — пол и подача, библиотека — пол, язык, описание. Если у голоса есть
    характер (стиль общения) — он первым: «С юмором · жен., турецкий, бархатный»."""
    out = {v["name"]: _with_style(_label(v), v.get("style") or "") for v in library_voices()}
    classic_rows = _cache.get("classic") or {}
    for name, label in GEMINI_LIVE_VOICE_LABELS.items():
        row = classic_rows.get(name.lower()) or {}
        if row.get("title"):
            label = f"{label.split(',')[0]}, {row['title']}"
        out[name] = _with_style(label, row.get("style") or "")
    return out


def library_names() -> List[str]:
    """Голоса, которые есть только у gemini-4-live (для подсказки «работает на Voksy Live Go 4»)."""
    return [v["name"] for v in library_voices()]


# ------------------------------------------------------------------ библиотека Google
def _field(obj: Dict[str, Any], snake: str) -> Any:
    """REST отдаёт поля в camelCase (displayName), документация пишет snake_case — читаем оба."""
    if snake in obj:
        return obj[snake]
    parts = snake.split("_")
    return obj.get(parts[0] + "".join(p.title() for p in parts[1:]))


def normalize_library_voice(raw: Dict[str, Any]) -> Dict[str, Any]:
    g = str(_field(raw, "gender") or "").lower()
    return {
        "name": str(_field(raw, "id") or _field(raw, "name") or "").replace("voices/", ""),
        "title": str(_field(raw, "display_name") or ""),
        "gender": "f" if g.startswith("f") else ("m" if g.startswith("m") else ""),
        "language_code": str(_field(raw, "language_code") or ""),
        "region_code": str(_field(raw, "region_code") or ""),
        "accent": str(_field(raw, "accent") or ""),
        "persona": str(_field(raw, "persona") or ""),
        "context": str(_field(raw, "context") or ""),   # «Conversational», «Audiobook», «News» (voices.list)
        "pitch": str(_field(raw, "pitch") or ""),
        "description": str(_field(raw, "description") or ""),
        "type": str(_field(raw, "type") or ""),
    }


def list_library(api_key: str, language_code: Optional[str] = None, gender: Optional[str] = None,
                 search: Optional[str] = None, accent: Optional[str] = None, voice_type: str = "prebuilt",
                 page_size: int = 200, max_pages: int = 20, timeout: float = 20.0,
                 region_code: Optional[str] = None) -> List[Dict[str, Any]]:
    """Голоса библиотеки Google (GET /v1beta/voices). Фильтры — как в API: язык (BCP-47, точное совпадение),
    пол (female/male/neutral), поиск по имени и описанию, акцент, тип (prebuilt / replicated / prompted)."""
    import httpx
    params: Dict[str, Any] = {"page_size": page_size}
    if voice_type:
        params["type"] = voice_type
    if language_code:
        params["language_code"] = language_code
    if gender:
        params["gender"] = gender
    if search:
        params["search"] = search
    if accent:
        params["accent"] = accent
    if region_code:
        params["region_code"] = region_code
    out: List[Dict[str, Any]] = []
    token = None
    for _ in range(max_pages):
        q = dict(params)
        if token:
            q["page_token"] = token
        r = httpx.get(VOICES_URL, params=q, headers={"x-goog-api-key": api_key}, timeout=timeout)
        if r.status_code >= 400:
            raise RuntimeError(f"Google voices.list {r.status_code}: {r.text[:300]}")
        data = r.json() or {}
        out += [normalize_library_voice(v) for v in (data.get("voices") or []) if isinstance(v, dict)]
        token = data.get("nextPageToken") or data.get("next_page_token")
        if not token:
            break
    return out


# ------------------------------------------------------------------ язык голоса
def speech_language_code(language: Optional[str]) -> Optional[str]:
    """Язык и акцент голоса для `speechConfig.languageCode` (Gemini 4 Live).

    Без него Google обуславливает готовые голоса на en-US — американский акцент перебивает указания промпта
    (документация Live API, «Change voice and language»). env GEMINI_SPEECH_LANGUAGE: auto (по умолчанию —
    язык карточки, без карточки — ru), none / off — не передавать, или свой код (ky, ru, ru-RU …).
    Коды — из таблицы языков Live API (`ky`, `ru`, без региона)."""
    import os
    raw = (os.getenv("GEMINI_SPEECH_LANGUAGE", "auto") or "auto").strip()
    low = raw.lower()
    if low in ("none", "off", "0", "false"):
        return None
    if low not in ("auto", ""):
        return raw
    lang = (language or "").strip().lower()
    if not lang:
        return "ru"
    base = lang.split("-")[0].split("_")[0]
    if base == "en":
        return "en-US"
    return base or "ru"
