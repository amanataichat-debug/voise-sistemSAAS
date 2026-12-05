"""Голоса библиотеки Gemini 4 Live: найти (кыргызские, русские…), послушать, открыть владельцам. Render Shell.

У Gemini 4 Live больше 2000 готовых голосов (у 3.8 — 30). Кабинет показывает 30 классических + те, что открыты
здесь (таблица gemini_library_voices, реестр backend/services/gemini_voices.py, видно всем воркерам через минуту).

    python scripts/gemini_voices.py --stats                       # сводка библиотеки: языки, регионы, близкие к нам
    python scripts/gemini_voices.py --find --region KZ            # голоса региона (KG, KZ, UZ, RU, TR …)
    python scripts/gemini_voices.py --find --lang ky              # голоса библиотеки на кыргызском
    python scripts/gemini_voices.py --find --lang ru --gender female --search warm
    python scripts/gemini_voices.py --find --lang ky --lang kk --lang ru   # несколько языков подряд
    python scripts/gemini_voices.py --sample NAME --lang ky        # послушать: голос говорит фразу (ссылка на 7 дней)
    python scripts/gemini_voices.py --sample NAME --text "Саламатсызбы! …"
    python scripts/gemini_voices.py --sample Aoede Kore Leda Puck --lang ky        # несколько голосов → одна страница
    python scripts/gemini_voices.py --sample Aoede --lang ky --codes ky,ky-KG,kk,none  # влияет ли язык голоса
    python scripts/gemini_voices.py --sample Aoede Kore --lang ky --prompts ru,ky,accent  # язык подсказки и акцент
    python scripts/gemini_voices.py --latency Aoede ru-ru-podcaster-1 --lang ky --rounds 6   # задержка ответа голоса
    python scripts/gemini_voices.py --voice-check en-gb-commercial-9 cs-cz-tutor-4   # звучит мужским или женским
    python scripts/gemini_voices.py --voice-check en-gb-commercial-9 --style energetic   # на подсказке кастинга
    python scripts/gemini_voices.py --roles                        # роли кастинга и характеры голосов
    python scripts/gemini_voices.py --casting female-velvet --lang ru --lang tr --lang az --max 12   # раунд кастинга
    python scripts/gemini_voices.py --casting male-calm --lang ru --lang tr --lang az --max 8 --dry  # только кандидаты
    python scripts/gemini_voices.py --casting female-young --style humor --lang ru --lang tr        # другой характер
    python scripts/gemini_voices.py --add NAME --title "бархатный, молодой" --style charming       # с характером
    python scripts/gemini_voices.py --add Sulafat --style warm     # характер классическому голосу
    python scripts/gemini_voices.py --add NAME [NAME …]            # открыть владельцам (данные голоса — из библиотеки)
    python scripts/gemini_voices.py --add NAME --title "Айзада — Бишкек" --gender f
    python scripts/gemini_voices.py --auto ky --max 12             # открыть все кыргызские голоса (до 12)
    python scripts/gemini_voices.py --list                         # открытые голоса
    python scripts/gemini_voices.py --refresh                      # дописать пол и язык голосам, где их нет
    python scripts/gemini_voices.py --disable NAME                 # скрыть из кабинета (карточки с ним → Aoede)

Кыргызских голосов в библиотеке может не быть (03.12.2026: `--lang ky` → 0). Это не мешает: язык и акцент речи
задаёт speechConfig.languageCode=ky (его ставит звонок по приветствию карточки), голос библиотеки даёт только тембр.
Берите близкие по звучанию (русские, казахские, узбекские, турецкие) и слушайте их с `--sample ИМЯ --lang ky`.

Ключ — GEMINI_API_KEY (или --key). Язык фильтра — BCP-47, как в таблице языков Live API (ky, ru, kk …); Google
сравнивает его точно, поэтому «ru» и «ru-RU» — разные запросы: если пусто, попробуйте второй вариант.
"""
import argparse
import asyncio
import base64
import contextlib
import io
import json
import os
import re
import sys
import time
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import backend.core.config  # noqa: F401,E402  — первым: иначе цикл импортов backend.core ↔ backend.db

from backend.services import gemini_voices as gv  # noqa: E402
from backend.services import voice_styles  # noqa: E402

WS_URL = ("wss://generativelanguage.googleapis.com/ws/"
          "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent")
SAMPLE_TEXT = {
    "ky": "Саламатсызбы! Мен сиздин жардамчыңызмын. Сизге ыңгайлуу убакытка жазып берейин: эртең саат беште болобу?",
    "ru": "Здравствуйте! Я ваш помощник. Давайте подберу удобное время: завтра в пять вечера подойдёт?",
}
# Подсказка диктору (--prompts): на каком языке инструкция и описан ли акцент. На звонке правило кыргызской речи
# у Gemini написано по-русски — проверяем, станет ли кыргызский чище, если писать его по-кыргызски (тексты вычитаны
# носителем-редактором). Значение — (system instruction, приставка к фразе).
SAMPLE_PROMPTS = {
    "ru": ("Ты диктор. Произноси присланную фразу дословно, живым разговорным голосом, без комментариев.",
           "Скажи дословно: "),
    "ky": ("Сен дикторсуң. Мен жиберген сүйлөмдү сөзмө-сөз, табигый сүйлөшкөндөй үн менен айт. "
           "Эч нерсе кошпо, түшүндүрбө.", "Сөзмө-сөз айт: "),
    "accent": ("Сен дикторсуң. Мен жиберген сүйлөмдү сөзмө-сөз, табигый сүйлөшкөндөй үн менен айт. "
               "Эч нерсе кошпо, түшүндүрбө. Сен Бишкекте чоңойгонсуң, кыргыз тили — эне тилиң. Кыргызча табигый "
               "жана так сүйлө: ө, ү, ң, ы тыбыштарын даана айт, сөздөрдүн аягындагы тыбыштарды түшүрбө, "
               "суроолорду суроо интонациясы менен айт. Орусча же англисче акцент менен сүйлөбө. "
               "YOU MUST SPEAK UNMISTAKABLY IN KYRGYZ WITH A NATIVE BISHKEK ACCENT.", "Сөзмө-сөз айт: "),
}

# Короткие реплики для замера задержки (как ответы агента на звонке).
LATENCY_TEXT = {
    "ky": ["Ооба, болот.", "Баасы беш миң сом.", "Эртең саат бирде келсеңиз болот.", "Жакшы, жазып койдум.",
           "Дагы суроо барбы?", "Рахмат, күтөбүз."],
    "ru": ["Да, конечно.", "Стоит пять тысяч сомов.", "Можно завтра в час дня.", "Хорошо, записала.",
           "Ещё вопросы есть?", "Спасибо, ждём вас."],
}


def _key(args) -> str:
    key = args.key or os.getenv("GEMINI_API_KEY", "")
    if not key:
        print("Нет ключа: задайте GEMINI_API_KEY или --key")
        sys.exit(1)
    return key


def _line(v) -> str:
    g = {"f": "жен.", "m": "муж."}.get(v.get("gender"), "—")
    extra = ", ".join(x for x in (v.get("accent"), v.get("persona"), v.get("pitch")) if x)
    desc = (v.get("description") or "").replace("\n", " ")[:90]
    return (f"  {v['name']:<24} {g:<5} {v.get('language_code') or '—':<7} {v.get('region_code') or '':<4} "
            f"{v.get('title') or '':<20} {extra:<28} {desc}")


def find(args) -> list:
    key = _key(args)
    langs = args.lang or [None]
    found = []
    for lang in langs:
        for region in (args.region or [None]):
            try:
                voices = gv.list_library(key, language_code=lang, gender=args.gender, search=args.search,
                                         accent=args.accent, voice_type=args.type, region_code=region)
            except Exception as exc:
                print(f"ПРОВАЛ: {exc}")
                continue
            print(f"\nЯзык {lang or 'любой'}{', регион ' + region if region else ''}: голосов {len(voices)}"
                  + (f" (показаны первые {args.limit})" if len(voices) > args.limit else ""))
            for v in voices[:args.limit]:
                print(_line(v))
            found += voices
    if args.lang and not found:
        print("\nПусто. Попробуйте код с регионом (ru-RU, ky-KG), --region KZ или сводку --stats. Голоса на другом "
              "языке тоже годятся: язык и акцент речи на звонке задаёт languageCode (ky), голос — только тембр.")
    return found


NEAR_LANGS = ("ky", "kk", "uz", "tg", "tk", "tr", "az", "tt", "ba", "mn", "ru")
NEAR_REGIONS = ("KG", "KZ", "UZ", "TJ", "TM", "TR", "AZ", "RU", "MN")
NEAR_WORDS = ("kyrgyz", "kazakh", "uzbek", "central asia", "turkic", "russian", "tatar", "bishkek", "almaty")


def stats(args) -> None:
    """Сводка всей библиотеки: сколько голосов на каком языке и в каком регионе + близкие к Центральной Азии."""
    from collections import Counter
    key = _key(args)
    try:
        voices = gv.list_library(key, voice_type=args.type, page_size=1000, max_pages=10)
    except Exception as exc:
        print(f"ПРОВАЛ: {exc}")
        return
    print(f"Голосов в библиотеке ({args.type or 'все типы'}): {len(voices)}")
    langs = Counter((v.get("language_code") or "—") for v in voices)
    regions = Counter((v.get("region_code") or "—") for v in voices)
    genders = Counter((v.get("gender") or "—") for v in voices)
    print("\nЯзыки (код: голосов): " + ", ".join(f"{k}: {n}" for k, n in langs.most_common()))
    print("\nРегионы: " + ", ".join(f"{k}: {n}" for k, n in regions.most_common(40)))
    print("\nПол: " + ", ".join(f"{k}: {n}" for k, n in genders.most_common()))
    accents = Counter((v.get("accent") or "—") for v in voices)
    print("\nАкценты: " + ", ".join(f"{k}: {n}" for k, n in accents.most_common(40)))

    def near(v):
        lang = (v.get("language_code") or "").lower().split("-")[0]
        text = " ".join(str(v.get(k) or "") for k in ("accent", "description", "persona", "title")).lower()
        return (lang in NEAR_LANGS or (v.get("region_code") or "").upper() in NEAR_REGIONS
                or any(w in text for w in NEAR_WORDS))
    close = [v for v in voices if near(v)]
    print(f"\nБлиже всего к нам (кыргызский, казахский, узбекский, турецкий, русский, регионы KG/KZ/UZ/RU…): {len(close)}")
    for v in close[:args.limit]:
        print(_line(v))
    if len(close) > args.limit:
        print(f"  … ещё {len(close) - args.limit} (--limit 300, чтобы увидеть все)")
    if voices and not any(v.get("language_code") for v in voices):
        print("\nУ голосов нет языка в ответе Google — фильтр --lang их не найдёт, ищите через --search / --region.")


_LIBRARY_INDEX: dict = {}


def _library_index(key: str) -> dict:
    """Все готовые голоса библиотеки по id (один раз за запуск: по полу, страницы по 1000)."""
    if not _LIBRARY_INDEX:
        for g in ("female", "male", "neutral"):
            for v in gv.list_library(key, gender=g, page_size=1000, max_pages=10):
                _LIBRARY_INDEX.setdefault(v["name"].lower(), v)
    return _LIBRARY_INDEX


def _lookup(key: str, name: str) -> dict:
    """Данные голоса из библиотеки по имени. Поиск Google (`search`) ищет по подписи и описанию, а не по id
    (05.12.2026: 21 голос кастинга записался без пола и языка) — поэтому сначала полный список по id, потом поиск
    (свои голоса, которых нет среди готовых)."""
    try:
        v = _library_index(key).get(name.lower())
        if v:
            return v
        for v in gv.list_library(key, search=name, voice_type="", max_pages=3):
            if v["name"].lower() == name.lower():
                return v
        print(f"  ({name}: у Google такого голоса нет — пол и язык не записаны)")
    except Exception as exc:
        print(f"  (данные голоса {name} не получены: {exc})")
    return {"name": name}


def _session():
    from backend.db.session import SessionLocal
    return SessionLocal()


def add(args, names) -> None:
    from backend.models.gemini_voice import GeminiLibraryVoice
    key = _key(args)
    db = _session()
    try:
        for name in names:
            classic = gv.is_classic(name)
            if classic and not (args.style or args.title):
                print(f"  {name}: классический голос — уже есть в кабинете (характер: --add {name} --style warm)")
                continue
            v = {"name": gv.resolve(name) or name} if classic else _lookup(key, name)
            row = db.query(GeminiLibraryVoice).filter(GeminiLibraryVoice.voice_name.ilike(v["name"])).first()
            if row is None:
                row = GeminiLibraryVoice(voice_name=v["name"])
                db.add(row)
            row.title = args.title or row.title or (None if classic else v.get("title")) or None
            row.gender = (args.gender or "")[:1].lower() or v.get("gender") or row.gender or None
            row.language_code = v.get("language_code") or row.language_code
            row.accent = v.get("accent") or row.accent
            row.description = v.get("description") or row.description
            if args.style:
                row.style = None if args.style == "none" else args.style
            row.active = True
            style = voice_styles.title(row.style)
            print(f"  {'характер задан' if classic else 'открыт'}: "
                  f"{_line({**v, 'title': row.title, 'gender': row.gender})}" + (f"  · характер: {style}" if style else ""))
        db.commit()
    finally:
        db.close()
    gv.invalidate()
    print("Готово: в кабинете голоса появятся в течение минуты (Voksy Live Go → голос).")


def refresh(args) -> None:
    """Дописать пол, язык, акцент и описание открытым голосам библиотеки, у которых их нет (подпись и характер —
    как были). Голоса, открытые до 05.12.2026, могли записаться без пола: на звонке тогда нет строки «говори женским
    голосом», а при откате на 3.8 — классического голоса того же рода."""
    from backend.models.gemini_voice import GeminiLibraryVoice
    key = _key(args)
    db = _session()
    fixed = 0
    try:
        for row in db.query(GeminiLibraryVoice).order_by(GeminiLibraryVoice.id):
            if gv.is_classic(row.voice_name) or (row.gender and row.language_code and row.description):
                continue
            v = _lookup(key, row.voice_name)
            if not v.get("gender") and not v.get("language_code"):
                continue
            row.gender = row.gender or v.get("gender") or None
            row.language_code = row.language_code or v.get("language_code")
            row.accent = row.accent or v.get("accent")
            row.description = row.description or v.get("description")
            fixed += 1
            print(f"  дописан: {_line({**v, 'title': row.title, 'gender': row.gender})}")
        db.commit()
    finally:
        db.close()
    gv.invalidate()
    print(f"Готово: дописано голосов — {fixed}.")


def auto(args) -> None:
    key = _key(args)
    voices = gv.list_library(key, language_code=args.auto, gender=args.gender, search=args.search,
                             voice_type="prebuilt")
    names = [v["name"] for v in voices if not gv.is_classic(v["name"])][:args.max]
    if not names:
        print(f"Голосов на языке {args.auto} в библиотеке нет")
        return
    print(f"Открываю {len(names)} голосов на {args.auto}:")
    add(args, names)


def list_open() -> None:
    from backend.models.gemini_voice import GeminiLibraryVoice
    db = _session()
    try:
        rows = db.query(GeminiLibraryVoice).order_by(GeminiLibraryVoice.id).all()
        if not rows:
            print("Голосов библиотеки в кабинете нет — только 30 классических")
        for r in rows:
            style = voice_styles.title(getattr(r, "style", None))
            print(("  " if r.active else "  [скрыт] ") + _line({"name": r.voice_name, "title": r.title or "",
                  "gender": r.gender, "language_code": r.language_code, "accent": r.accent,
                  "description": r.description}) + (f"  · характер: {style}" if style else ""))
    finally:
        db.close()


def disable(names) -> None:
    from backend.models.gemini_voice import GeminiLibraryVoice
    db = _session()
    try:
        for name in names:
            row = db.query(GeminiLibraryVoice).filter(GeminiLibraryVoice.voice_name.ilike(name)).first()
            if row is None:
                print(f"  {name}: такого открытого голоса нет")
                continue
            row.active = False
            print(f"  {name}: скрыт (карточки с этим голосом говорят голосом по умолчанию)")
        db.commit()
    finally:
        db.close()
    gv.invalidate()


def _setup(model: str, voice: str, lang: str, prompt: str = "ru", system: str = "", field: str = "name") -> dict:
    # field="voice" — голос в speechConfig.voiceConfig.voice (документация Live: «prebuilt name, voice_… ID или
    # voicekey_…»), иначе prebuiltVoiceConfig.voiceName — как на звонке. --voice-check сравнивает оба.
    speech = ({"voiceConfig": {"voice": voice}} if field == "voice"
              else {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}})
    if lang and lang.lower() not in ("none", "off"):
        speech["languageCode"] = lang
    text = system or SAMPLE_PROMPTS.get(prompt, SAMPLE_PROMPTS["ru"])[0]
    return {"model": f"models/{model}",
            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": speech},
            "systemInstruction": {"parts": [{"text": text}]},
            "outputAudioTranscription": {}}


async def _open(ws, setup: dict) -> bool:
    import websockets
    await ws.send(json.dumps({"setup": setup}))
    try:
        first = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
    except websockets.exceptions.ConnectionClosed as exc:
        print(f"ПРОВАЛ: Google закрыл сессию: код {exc.code}, «{exc.reason}»")
        return False
    if "setupComplete" not in first:
        print(f"ПРОВАЛ: {json.dumps(first, ensure_ascii=False)[:300]}")
        return False
    return True


async def _say(ws, text: str, prefix: str = "Скажи дословно: "):
    """Одна реплика: (звук PCM16 24 кГц, расшифровка, секунд до первого звука или None)."""
    import websockets
    await ws.send(json.dumps({"realtimeInput": {"text": f"{prefix}{text}"}}))
    pcm, said, started, first_at = b"", "", time.time(), None
    while time.time() - started < 30:
        try:
            msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
        except (asyncio.TimeoutError, websockets.exceptions.ConnectionClosed):
            break
        sc = msg.get("serverContent") or {}
        for part in (sc.get("modelTurn") or {}).get("parts", []):
            data = (part.get("inlineData") or {}).get("data")
            if data:
                pcm += base64.b64decode(data)
                first_at = first_at or time.time() - started
        said += (sc.get("outputTranscription") or {}).get("text", "")
        if sc.get("turnComplete"):
            break
    return pcm, said, first_at


def _wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(pcm)
    return buf.getvalue()


async def _sample_one(key: str, model: str, voice: str, code: str, text: str, prompt: str = "ru") -> dict:
    """Одна запись: голос `voice` с языком голоса `code` («none» — поле не передаётся) и подсказкой диктору
    `prompt` (SAMPLE_PROMPTS) говорит `text`."""
    import websockets
    res = {"voice": voice, "code": code, "prompt": prompt, "pcm": b"", "said": "", "first_at": None, "error": ""}
    try:
        async with websockets.connect(f"{WS_URL}?key={key}", max_size=15 * 1024 * 1024, open_timeout=20) as ws:
            await ws.send(json.dumps({"setup": _setup(model, voice, code, prompt)}))
            try:
                first = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
            except websockets.exceptions.ConnectionClosed as exc:
                res["error"] = f"Google закрыл сессию: код {exc.code}, «{exc.reason}»"
                return res
            if "setupComplete" not in first:
                res["error"] = json.dumps(first, ensure_ascii=False)[:300]
                return res
            res["pcm"], res["said"], res["first_at"] = await _say(ws, text, SAMPLE_PROMPTS.get(prompt, SAMPLE_PROMPTS["ru"])[1])
    except Exception as exc:  # сеть, таймаут открытия
        res["error"] = f"{type(exc).__name__}: {exc}"
    if not res["pcm"] and not res["error"]:
        res["error"] = "звука нет"
    return res


def _page(lang: str, text: str, model: str, rows: list) -> str:
    """Одна страница со всеми записями: слушать подряд и сравнивать (телефон и компьютер)."""
    import html as h
    try:
        labels = gv.labels()
    except Exception:
        labels = {}
    body = []
    for r in rows:
        label = labels.get(r["voice"], "")
        src = r.get("url") or r.get("file")  # без R2 — файл рядом со страницей
        if src:
            meta = f"{r['seconds']:.1f} с звука · первый звук через {r['first_at']:.2f} с"
            player = f'<audio controls preload="none" src="{h.escape(src)}"></audio>'
            said = f'<div class="said">Сказал: «{h.escape(r["said"].strip())}»</div>'
        else:
            meta, player, said = "", "", f'<div class="err">Не записалось: {h.escape(r.get("error") or "")}</div>'
        body.append(
            f'<div class="row"><div class="head"><b>{h.escape(r["voice"])}</b> '
            f'<span class="code">язык голоса: {h.escape(r["code"])} · подсказка: {h.escape(r.get("prompt") or "ru")}</span></div>'
            f'<div class="label">{h.escape(label)}</div><div class="meta">{h.escape(meta)}</div>{player}{said}</div>')
    return (
        '<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">'
        f'<title>Голоса Gemini — {h.escape(lang)}</title><style>'
        'body{font:16px/1.4 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:16px;background:#f5f7fb;color:#111}'
        'h1{font-size:20px;margin:0 0 6px}.text{color:#444;margin:0 0 16px}'
        '.row{background:#fff;border-radius:12px;padding:12px 14px;margin:0 0 10px;box-shadow:0 1px 3px #0001}'
        '.head b{font-size:17px}.code{color:#2a5ce8;font-size:13px;margin-left:6px}.label{color:#555;font-size:14px}'
        '.meta{color:#777;font-size:13px;margin:2px 0 6px}audio{width:100%}.said{color:#555;font-size:13px;margin-top:4px}'
        '.err{color:#b00020}</style></head><body>'
        f'<h1>Голоса Gemini · {h.escape(model)} · {h.escape(lang)}</h1>'
        f'<p class="text">Фраза: «{h.escape(text)}»</p>{"".join(body)}</body></html>')


async def sample(args) -> None:
    """Голоса говорят одну фразу (gemini-4-live, язык голоса `--lang` или каждый из `--codes`): WAV в --out,
    ссылка на каждую запись и одна страница со всеми записями для сравнения (R2, 7 дней)."""
    key = _key(args)
    lang = (args.lang or ["ky"])[0]
    text = args.text or SAMPLE_TEXT.get(lang.split("-")[0], SAMPLE_TEXT["ru"])
    codes = [c.strip() for c in (args.codes or lang).split(",") if c.strip()] or [lang]
    prompts = [p.strip() for p in (args.prompts or "ru").split(",") if p.strip() in SAMPLE_PROMPTS] or ["ru"]
    try:
        from backend.services.r2_storage import R2StorageService as R2
        r2_ok = R2.objects_available()
    except Exception:
        R2, r2_ok = None, False
    os.makedirs(args.out, exist_ok=True)
    stamp = int(time.time())
    rows = []
    combos = [(v, c, p) for v in args.sample for c in codes for p in prompts]
    for voice, code, prompt in combos:
        tag = f"язык {code}" + (f", подсказка {prompt}" if len(prompts) > 1 or prompt != "ru" else "")
        r = await _sample_one(key, args.model, voice, code, text, prompt)
        rows.append(r)
        if r["error"]:
            print(f"Голос {voice}, {tag}: ПРОВАЛ: {r['error']}")
            continue
        r["seconds"] = len(r["pcm"]) / 48000
        print(f"Голос {voice}, {tag}: {r['seconds']:.1f} с звука, первый звук через {r['first_at']:.2f} с")
        print(f"Сказал: «{r['said'].strip()}»")
        name = f"{voice}-{code}-{prompt}-{stamp}.wav"
        data = _wav(r["pcm"])
        path = os.path.join(args.out, name)
        with open(path, "wb") as f:
            f.write(data)
        r["file"] = name
        print(f"Файл: {path}")
        if r2_ok:
            try:
                r2_key = f"bench/gemini-voices/{name}"
                if await R2.put_object(r2_key, data, "audio/wav"):
                    r["url"] = R2.presigned_url(r2_key, 7 * 24 * 3600, filename=name)
                    print(f"Послушать (7 дней): {r['url']}")
            except Exception as exc:
                print(f"(ссылка не создана: {exc})")
    if len(rows) > 1:
        page = _page(lang, text, args.model, rows)
        name = f"compare-{lang}-{stamp}.html"
        with open(os.path.join(args.out, name), "w", encoding="utf-8") as f:
            f.write(page)
        url = None
        if r2_ok:
            try:
                r2_key = f"bench/gemini-voices/{name}"
                if await R2.put_object(r2_key, page.encode("utf-8"), "text/html; charset=utf-8"):
                    url = R2.presigned_url(r2_key, 7 * 24 * 3600)
            except Exception as exc:
                print(f"(страница не загружена: {exc})")
        ok = sum(1 for r in rows if not r["error"])
        print(f"\nЗаписей: {ok} из {len(rows)}.")
        print(f"Все записи на одной странице (7 дней): {url}" if url
              else f"Страница: {os.path.join(args.out, name)}")


async def latency(args) -> None:
    """Задержка ответа голоса: одна сессия на голос, несколько коротких реплик подряд (как ответы на звонке),
    секунд от реплики до первого звука. Голоса идут по кругу, чтобы колебания сети ложились на всех поровну."""
    import statistics
    import websockets
    key = _key(args)
    lang = (args.lang or ["ky"])[0]
    phrases = LATENCY_TEXT.get(lang.split("-")[0], LATENCY_TEXT["ru"])
    rounds = max(1, args.rounds)
    times = {v: [] for v in args.latency}
    fails = {v: 0 for v in args.latency}
    async with contextlib.AsyncExitStack() as stack:
        socks = {}
        for v in args.latency:
            ws = await stack.enter_async_context(
                websockets.connect(f"{WS_URL}?key={key}", max_size=15 * 1024 * 1024, open_timeout=20))
            if await _open(ws, _setup(args.model, v, lang)):
                socks[v] = ws
            else:
                print(f"  (голос {v} пропущен)")
        for i in range(rounds):
            for v, ws in socks.items():
                try:
                    pcm, _said, first_at = await _say(ws, phrases[i % len(phrases)])
                except websockets.exceptions.ConnectionClosed:
                    first_at = None
                if first_at is None:
                    fails[v] += 1
                else:
                    times[v].append(first_at)
            print(f"  круг {i + 1}/{rounds}: " + ", ".join(
                f"{v} {times[v][-1]:.2f}" if times[v] else f"{v} —" for v in socks))
    print(f"\nМодель {args.model}, язык {lang}, реплик на голос: {rounds}. Секунд от реплики до первого звука:")
    rows = sorted((statistics.median(t), v) for v, t in times.items() if t)
    for med, v in rows:
        t = times[v]
        extra = f", без звука {fails[v]}" if fails[v] else ""
        print(f"  {v:28} медиана {med:.2f}  (лучшая {min(t):.2f}, худшая {max(t):.2f}{extra})")
    for v, t in times.items():
        if not t:
            print(f"  {v:28} звука нет")


# ====================================================================== кастинг (раунды 4–6, docs/tz_gemini4_voices.md)
# Роль = кого ищем: пол, слова описания голоса у Google (вес), что не подходит, возраст, высота голоса, классические
# голоса-кандидаты, эталоны (голоса, которые владелец уже одобрил) и характер по умолчанию (voice_styles.STYLES).
# Тексты ролей — только для подбора; на звонок уходит характер голоса, который владелец задаст при --add --style.
_AVOID_COMMON = ("shrill", "piercing", "nasal", "robotic", "monotone", "cartoon", "childlike", "child", "kid")
ROLES = {
    "female-velvet": {
        "title": "Женский бархатный, чувственный, молодой", "gender": "f", "style": "charming",
        "label": "бархатный, молодой",
        "words": {"velvet": 3, "sultry": 3, "smooth": 2, "silky": 2, "husky": 2, "warm": 2, "charming": 2,
                  "alluring": 2, "seductive": 2, "sensual": 2, "confident": 2, "young": 2, "youthful": 2,
                  "breathy": 1, "low": 1, "rich": 1, "soft": 1, "energetic": 1, "friendly": 1, "sales": 1,
                  "intimate": 1},
        "avoid": _AVOID_COMMON + ("high-pitched", "harsh", "elderly", "old", "older", "grandmother", "newsreader",
                                  "news", "formal", "stern", "strict"),
        "pitch": ("low", "medium"), "age": (20, 38),
        "classics": ["Sulafat", "Despina", "Achernar", "Vindemiatrix", "Gacrux", "Kore", "Leda", "Laomedeia"],
        "exclude": ["ru-ru-podcaster-1", "tr-tr-tutor-1"],   # владелец: «звучит неприятно» (раунд 3)
    },
    "female-sales": {
        "title": "Женский энергичный, «отдел продаж»", "gender": "f", "style": "energetic", "label": "энергичный",
        "words": {"energetic": 3, "upbeat": 2, "confident": 2, "enthusiastic": 2, "lively": 2, "sales": 2,
                  "persuasive": 2, "dynamic": 2, "bright": 1, "friendly": 1, "warm": 1, "eager": 1,
                  "engaging": 2, "commerce": 2, "commercial": 2, "influencer": 2, "marketing": 1},
        "avoid": _AVOID_COMMON + ("high-pitched", "elderly", "old", "sleepy", "whisper"),
        "pitch": ("medium",), "age": (22, 40),
        "classics": ["Laomedeia", "Kore", "Zephyr", "Autonoe"], "exclude": ["tr-tr-tutor-1"],
    },
    "female-young": {
        "title": "Молодая девушка, студентка, позитивная", "gender": "f", "style": "positive", "label": "молодой, позитивный",
        "words": {"young": 3, "youthful": 3, "cheerful": 2, "bright": 2, "playful": 2, "bubbly": 2, "student": 2,
                  "girl": 1, "friendly": 1, "upbeat": 1, "positive": 2},
        "avoid": _AVOID_COMMON + ("elderly", "old", "older", "mature", "grandmother", "deep"),
        "pitch": ("medium", "high"), "age": (18, 27),
        "classics": ["Leda", "Zephyr", "Laomedeia", "Autonoe"],
    },
    "female-sales-young": {
        # владелец 04.12.2026: «девушка 18–25, приятная, для продаж: быстро отвечает, быстро и логично объясняет,
        # позитивная, живая; в основном быстрые, бархатные — можно, медленных 2–3» (медленные — female-velvet --age-max 25)
        "title": "Девушка 18–25: быстрая, живая, позитивная — продажи и консультации", "gender": "f",
        "style": "energetic", "label": "молодая, быстрая",
        "words": {"young": 3, "youthful": 3, "energetic": 2, "upbeat": 2, "lively": 2, "cheerful": 2, "fast": 2,
                  "quick": 2, "brisk": 2, "snappy": 2, "eager": 2, "bright": 2, "engaging": 2, "confident": 2,
                  "persuasive": 2, "velvet": 2, "velvety": 2, "smooth": 2, "commerce": 2, "commercial": 2,
                  "influencer": 2, "crisp": 1, "articulate": 1, "clear": 1, "friendly": 1, "warm": 1, "bubbly": 1,
                  "playful": 1, "breezy": 1, "conversational": 1, "marketing": 1, "positive": 1},
        "avoid": _AVOID_COMMON + ("elderly", "old", "older", "mature", "grandmother", "motherly", "senior", "wise",
                                  "seasoned", "slow", "unhurried", "deliberate", "sleepy", "meditation", "audiobook",
                                  "documentary", "authoritative", "stern", "harsh", "raspy", "gravelly",
                                  "newsreader", "high-pitched"),
        "pitch": ("medium",), "age": (18, 25), "age_strict": True,
        "classics": ["Leda", "Laomedeia", "Autonoe", "Zephyr", "Aoede"],
        "exclude": ["ru-ru-podcaster-1", "tr-tr-tutor-1"],
    },
    "female-anime": {
        # владелец 04.12.2026: «можно добавить пару голосов как в аниме — японский диктор, говорит по-кыргызски»
        "title": "Девушка в стиле аниме: японский диктор говорит по-кыргызски (2–3 голоса для разнообразия)",
        "gender": "f", "style": "positive", "label": "аниме, звонкий",
        "words": {"anime": 3, "kawaii": 3, "cute": 3, "idol": 2, "bubbly": 2, "playful": 2, "cheerful": 2,
                  "bright": 2, "sweet": 2, "youthful": 2, "young": 2, "energetic": 1, "lively": 1, "friend": 1},
        "avoid": ("shrill", "piercing", "nasal", "robotic", "monotone", "elderly", "old", "older", "mature",
                  "grandmother", "motherly", "deep", "stern", "authoritative", "raspy", "gravelly"),
        "pitch": ("medium", "high"), "age": (16, 25), "age_strict": True,
        "classics": ["Leda", "Zephyr"],
    },
    "female-tender": {
        "title": "Женский нежный, мягкий, молодой", "gender": "f", "style": "warm", "label": "нежный, мягкий",
        "words": {"tender": 3, "gentle": 3, "soft": 3, "sweet": 2, "delicate": 2, "airy": 2, "young": 2,
                  "youthful": 2, "warm": 1, "kind": 1, "soothing": 1, "breathy": 1, "smooth": 1, "friendly": 1},
        "avoid": _AVOID_COMMON + ("harsh", "stern", "strict", "raspy", "gravelly", "elderly", "old", "older",
                                  "grandmother", "authoritative", "newsreader", "news"),
        "pitch": ("medium", "high"), "age": (19, 32),
        "classics": ["Achernar", "Vindemiatrix", "Leda", "Aoede", "Despina"],
        "exclude": ["ru-ru-podcaster-1", "tr-tr-tutor-1"],
    },
    "female-warm": {
        "title": "Женщина тёплая, «домашний» голос", "gender": "f", "style": "warm", "label": "тёплый, домашний",
        "words": {"warm": 3, "caring": 2, "gentle": 2, "kind": 2, "soothing": 2, "motherly": 2, "homely": 2,
                  "cozy": 2, "soft": 1, "friendly": 1},
        "avoid": _AVOID_COMMON + ("harsh", "stern", "formal", "high-pitched"),
        "pitch": ("low", "medium"), "age": (28, 50),
        "classics": ["Sulafat", "Vindemiatrix", "Achernar", "Aoede"],
    },
    "female-mature": {
        "title": "Женщина зрелая, спокойная", "gender": "f", "style": "calm", "label": "зрелый, спокойный",
        "words": {"mature": 3, "calm": 2, "composed": 2, "measured": 2, "wise": 2, "reassuring": 2, "steady": 1,
                  "professional": 1, "rich": 1, "warm": 1},
        "avoid": _AVOID_COMMON + ("young", "youthful", "girl", "bubbly", "high-pitched"),
        "pitch": ("low", "medium"), "age": (40, 65),
        "classics": ["Gacrux", "Vindemiatrix", "Kore", "Callirrhoe"],
    },
    "male-calm": {
        "title": "Мужской спокойный, деловой, низкий — как concierge и storyteller", "gender": "m", "style": "calm",
        "label": "спокойный, деловой",
        "words": {"calm": 3, "deep": 3, "storyteller": 3, "concierge": 3, "low": 2, "warm": 2, "narrator": 2,
                  "velvet": 2, "smooth": 2, "rich": 2, "resonant": 2, "baritone": 2, "polite": 2, "reassuring": 2,
                  "composed": 1, "measured": 1, "confident": 1, "clear": 1, "professional": 1, "soothing": 1},
        "avoid": _AVOID_COMMON + ("high-pitched", "teen", "boyish", "hyper", "excited", "squeaky"),
        "pitch": ("low", "medium"), "age": (30, 65), "like": ("concierge", "storyteller"),
        "reference": ["ru-ru-concierge-1", "tr-tr-storyteller-1"],   # владелец: понравились (раунд 3)
        "classics": ["Schedar", "Umbriel", "Algenib", "Achird"],
    },
    "male-deep": {
        "title": "Мужской низкий, бархатный — как storyteller", "gender": "m", "style": "calm", "label": "низкий, бархатный",
        "words": {"deep": 3, "low": 3, "velvet": 3, "storyteller": 3, "rich": 2, "resonant": 2, "baritone": 2,
                  "bass": 2, "husky": 2, "smooth": 2, "narrator": 2, "gravelly": 1, "warm": 1},
        "avoid": _AVOID_COMMON + ("high-pitched", "teen", "boyish", "squeaky", "thin"),
        "pitch": ("low",), "age": (30, 70), "like": ("storyteller",),
        "reference": ["tr-tr-storyteller-1"], "classics": ["Algenib", "Charon", "Enceladus"],
    },
    "male-announcer": {
        "title": "Мужской дикторский", "gender": "m", "style": "serious", "label": "дикторский",
        "words": {"announcer": 3, "broadcast": 3, "radio": 2, "narrator": 2, "presenter": 2, "articulate": 2,
                  "clear": 2, "authoritative": 2, "host": 1, "professional": 1, "informative": 1},
        "avoid": _AVOID_COMMON + ("teen", "boyish", "whisper", "mumbling"),
        "pitch": ("low", "medium"), "age": (28, 60), "classics": ["Charon", "Rasalgethi", "Iapetus"],
    },
    "male-young": {
        "title": "Молодой парень: быстрый, живой, с юмором — продажи и консультации", "gender": "m",
        "style": "energetic", "label": "молодой, быстрый",
        "words": {"young": 3, "youthful": 3, "energetic": 2, "upbeat": 2, "lively": 2, "cheerful": 2, "fast": 2,
                  "quick": 2, "brisk": 2, "snappy": 2, "witty": 2, "playful": 2, "charismatic": 2, "dynamic": 1,
                  "enthusiastic": 1, "friendly": 1, "casual": 1, "conversational": 1, "confident": 1, "bright": 1,
                  "sales": 1, "sarcastic": 1, "excitable": 1, "eager": 2, "engaging": 2, "breezy": 1,
                  "crisp": 1, "colorful": 1, "commerce": 2, "commercial": 2, "influencer": 2, "marketing": 1,
                  "peer": 1, "friend": 1},
        # владелец 04.12.2026: «мужские голоса как стариковские, много думают» — отсекаем возраст и медленную подачу
        "avoid": _AVOID_COMMON + ("elderly", "old", "older", "mature", "grandfather", "grandfatherly", "senior",
                                  "wise", "seasoned", "gravelly", "raspy", "slow", "deliberate", "sleepy",
                                  "audiobook", "documentary", "meditation", "unhurried", "authoritative"),
        "pitch": ("medium",), "pitch_avoid": ("low",), "age": (18, 30),
        "classics": ["Puck", "Fenrir", "Sadachbia", "Zubenelgenubi", "Achird"],
    },
    "male-sales": {
        "title": "Мужчина-продавец, уверенный", "gender": "m", "style": "energetic", "label": "уверенный продавец",
        "words": {"confident": 3, "persuasive": 3, "energetic": 2, "friendly": 2, "sales": 2, "assertive": 2,
                  "charismatic": 2, "firm": 1, "upbeat": 1, "warm": 1, "engaging": 2, "commerce": 2,
                  "commercial": 2, "marketing": 1},
        "avoid": _AVOID_COMMON + ("timid", "shy", "whisper", "elderly"),
        "pitch": ("low", "medium"), "age": (26, 45), "classics": ["Alnilam", "Orus", "Sadaltager"],
    },
    "male-senior": {
        "title": "Пожилой мужчина, солидный", "gender": "m", "style": "calm", "label": "солидный, в возрасте",
        "words": {"elderly": 3, "senior": 3, "mature": 2, "older": 2, "wise": 2, "authoritative": 2, "seasoned": 2,
                  "distinguished": 2, "grandfather": 2, "deep": 1, "gravelly": 1, "old": 1},
        "avoid": _AVOID_COMMON + ("young", "youthful", "teen", "boyish"),
        "pitch": ("low", "medium"), "age": (55, 85), "classics": ["Algenib", "Schedar", "Rasalgethi"],
    },
}

_AGE_WORDS = {"teens": 16, "twenties": 25, "thirties": 35, "forties": 45, "fifties": 55, "sixties": 65,
              "seventies": 75}


def voice_lang(v: dict) -> str:
    """Язык диктора: из language_code, иначе из имени голоса (ru-ru-concierge-1 → ru)."""
    code = (v.get("language_code") or "").lower()
    if code:
        return code.split("-")[0].split("_")[0]
    head = (v.get("name") or "").lower().split("-")[0]
    return head if len(head) == 2 and head.isalpha() else ""


def name_persona(v: dict) -> str:
    """Персона из id голоса библиотеки: ru-ru-concierge-1 → concierge (у классических — пусто)."""
    parts = (v.get("name") or "").lower().split("-")
    if len(parts) >= 4 and parts[-1].isdigit():
        return "-".join(parts[2:-1])
    return ""


def voice_persona(v: dict) -> str:
    """Персона голоса: из id (ru-ru-concierge-1 → concierge), иначе поле persona Google (свободный текст,
    «Warm, Friendly», «Narrator»)."""
    return name_persona(v) or str(v.get("persona") or "").lower()


def voice_age(text: str):
    """Возраст диктора из описания Google («around 32 years old», «in her 30s», «thirties», «около 45 лет»)."""
    import re
    t = (text or "").lower()
    m = re.search(r"\b(\d{2})\s*(?:-\s*|\s)?(?:years?|yrs?|year-old|y/o|лет|года|год)\b", t)
    if m and 12 <= int(m.group(1)) <= 95:
        return int(m.group(1))
    m = re.search(r"\b(?:(early|mid|late)[\s-]+)?([1-8])0s\b", t)
    if m:   # «Late 20s» = 28, «early 20s» = 22, «20s» = 25
        return int(m.group(2)) * 10 + {"early": 2, "mid": 5, "late": 8}.get(m.group(1) or "", 5)
    for w, age in _AGE_WORDS.items():
        if w in t:
            return age
    return None


_AGE_PHRASE = re.compile(r"\byears?[\s-]+old\b|\byear-olds?\b")


def _has_word(text: str, word: str) -> bool:
    import re
    return re.search(r"(?<![a-z])" + re.escape(word), text) is not None


def score_voice(v: dict, role: dict, style: str = "") -> tuple:
    """(очки, почему) — насколько голос подходит роли: слова описания, нежелательные слова, высота, возраст,
    персона как у эталона, слова характера."""
    persona = name_persona(v)
    # всё, что Google пишет о голосе: описание, имя в каталоге, акцент, персона и контекст (свободный текст), высота
    text = " ".join(str(v.get(k) or "") for k in ("description", "title", "accent", "persona", "context", "pitch")
                    ).lower() + " " + persona
    # 04.12.2026: Google пишет «22-year-old Concierge» — слово «old» из возраста считалось «пожилой» (−3 каждому),
    # и из 981 голоса в кастинг не прошёл 943. Возраст берём числом (voice_age), а для слов — без «year-old».
    words = _AGE_PHRASE.sub(" ", text)
    score, why = 0, []
    for w, weight in role.get("words", {}).items():
        if _has_word(words, w):
            score += weight
            why.append(w)
    st = voice_styles.get(style)
    for w in (st or {}).get("words", ()):
        if w not in role.get("words", {}) and _has_word(words, w):
            score += 1
            why.append(w)
    for w in role.get("avoid", ()):
        if _has_word(words, w):
            score -= 3
            why.append("−" + w)
    pitch = (v.get("pitch") or "").lower()
    if pitch and role.get("pitch"):
        if any(p in pitch for p in role["pitch"]):
            score += 1
            why.append(f"высота {pitch}")
        elif "high" in pitch and "high" not in role["pitch"]:
            score -= 2
            why.append(f"−высота {pitch}")
    if pitch and any(p in pitch for p in role.get("pitch_avoid", ())):
        score -= 2                       # у молодого парня низкий голос звучит старше
        why.append(f"−высота {pitch}")
    age = voice_age(text)
    lo, hi = role.get("age") or (0, 200)
    if age is not None:
        if lo <= age <= hi:
            score += 1
            why.append(f"{age} лет")
        elif role.get("age_strict") and age > hi:
            score -= 100                 # владелец 04.12.2026: девушки «максимум до 25» — старше не берём совсем
            why.append(f"−{age} лет (старше {hi})")
        elif age < lo - 6 or age > hi + 6:
            score -= 2
            why.append(f"−{age} лет")
    liked = next((w for w in role.get("like", ()) if w == persona or _has_word(words, w)), None)
    if liked:
        score += 3
        why.append(f"как {liked}")
    return score, why


def pick_candidates(voices: list, role: dict, style: str, langs: list, regions: list, max_n: int,
                    skip: set = frozenset(), stats: dict = None, trust_gender: bool = False) -> list:
    """Кандидаты роли из библиотеки: пол роли, язык диктора из langs (или регион из regions); лучшие из каждого
    языка по очереди (чтобы не было 12 русских), не больше max_n. Классические и skip — мимо.

    Мимо идут только голоса с отрицательными очками (в описании — «пронзительный», «диктор новостей», не тот
    возраст). Голос без описания (0 очков) остаётся кандидатом, просто ниже подходящих по словам: 04.12.2026 на
    Render из 1096 женских голосов не прошёл ни один — Google в списке почти не пишет описаний, а отбор требовал
    очков > 0. stats — воронка для --dry (сколько отсеяно на каждом шаге). trust_gender — список уже отфильтрован
    по полу на стороне Google, пустой пол не штрафуем."""
    langs = [l.lower().split("-")[0] for l in (langs or [])]
    regions = [r.upper() for r in (regions or [])]
    st = stats if stats is not None else {}
    for k in ("total", "skipped", "wrong_gender", "wrong_lang", "lang_ok", "with_text", "negative", "kept"):
        st.setdefault(k, 0)
    st.setdefault("langs_seen", {})
    st.setdefault("samples", [])
    groups: dict = {}
    seen = set()
    for v in voices:
        st["total"] += 1
        name = (v.get("name") or "").lower()
        if not name or name in seen or gv.is_classic(name) or name in skip:
            st["skipped"] += 1
            continue
        seen.add(name)
        if role.get("gender") and v.get("gender") and v["gender"] != role["gender"]:
            st["wrong_gender"] += 1
            continue
        lang, region = voice_lang(v), (v.get("region_code") or "").upper()
        key = lang or "—"
        st["langs_seen"][key] = st["langs_seen"].get(key, 0) + 1
        if langs or regions:
            if lang in langs:
                group = lang
            elif region and region in regions:
                group = region
            else:
                st["wrong_lang"] += 1
                continue
        else:
            group = lang or "—"
        st["lang_ok"] += 1
        if any(v.get(k) for k in ("description", "persona", "context")):
            st["with_text"] += 1
        if len(st["samples"]) < 4:
            st["samples"].append(v)
        score, why = score_voice(v, role, style)
        if not v.get("gender") and not trust_gender:
            score -= 1   # пол неизвестен — ниже тех, у кого он указан
            why.append("−пол не указан")
        if score < 0:
            st["negative"] += 1
            if any("(старше" in w for w in why):
                st["too_old"] = st.get("too_old", 0) + 1
            continue
        st["kept"] += 1
        groups.setdefault(group, []).append({**v, "score": score, "why": why or ["описания нет"], "group": group})
    order = [g for g in langs + regions if g in groups] + [g for g in groups if g not in langs + regions]
    for g in order:
        groups[g].sort(key=lambda x: -x["score"])
    out, i = [], 0
    while len(out) < max_n and any(i < len(groups[g]) for g in order):
        for g in order:
            if i < len(groups[g]) and len(out) < max_n:
                out.append(groups[g][i])
        i += 1
    return out


# Пол диктора первой строкой подсказки (04.12.2026: на кастинге девушек владелец услышал парней — манера характера
# написана в мужском роде «Ты энергичный продавец…», и Gemini 4 по ней уводил женский голос в мужской; на звонке
# то же делает voice_hints.gemini_prompt_head — «говори женским голосом, в женском роде»).
GENDER_LINES = {
    "f": "Ты девушка: говори своим женским голосом, в женском роде («рада», «готова», «записала»). "
         "YOU ARE A YOUNG WOMAN: KEEP YOUR OWN FEMALE VOICE.",
    "m": "Ты парень: говори своим мужским голосом, в мужском роде («рад», «готов», «записал»). "
         "YOU ARE A YOUNG MAN: KEEP YOUR OWN MALE VOICE.",
}


def _casting_system(lang: str, style: str, gender: str = "") -> tuple:
    """Подсказка диктору кастинга: (system instruction, приставка к фразе). Пол голоса — первой строкой, кыргызская
    фраза — с правилом произношения по-кыргызски (раунд 3: так кыргызский чище), манера — описание характера."""
    base_sys, prefix = SAMPLE_PROMPTS["accent" if lang == "ky" else "ru"]
    if gender in GENDER_LINES:
        base_sys = GENDER_LINES[gender] + "\n" + base_sys
    hint = voice_styles.dictor_hint(style)
    if hint:
        base_sys += "\nМанера (характер голоса), передай её интонацией, не меняя слов: " + hint
    return base_sys, prefix


async def _open_quiet(ws, setup: dict) -> str:
    """setup → «» если открылось, иначе текст ошибки (без печати: кастинг идёт параллельно)."""
    import websockets
    await ws.send(json.dumps({"setup": setup}))
    try:
        first = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
    except websockets.exceptions.ConnectionClosed as exc:
        return f"Google закрыл сессию: код {exc.code}, «{exc.reason}»"
    except asyncio.TimeoutError:
        return "Google не ответил на setup за 15 с"
    return "" if "setupComplete" in first else json.dumps(first, ensure_ascii=False)[:300]


async def _cast_take(key: str, model: str, voice: str, lang: str, style: str, text: str, rounds: int,
                     gender: str = "") -> dict:
    """Одна сессия: голос с языком голоса `lang` говорит фразу продавца в характере `style`, затем `rounds`
    коротких реплик (как ответы на звонке) — секунды до первого звука. Одна повторная попытка при сбое."""
    import websockets
    system, prefix = _casting_system(lang, style, gender)
    phrases = LATENCY_TEXT.get(lang, LATENCY_TEXT["ru"])
    res = {"pcm": b"", "said": "", "first_at": None, "lat": [], "error": ""}
    for attempt in range(2):
        res.update(pcm=b"", said="", first_at=None, lat=[], error="")
        try:
            async with websockets.connect(f"{WS_URL}?key={key}", max_size=15 * 1024 * 1024, open_timeout=20) as ws:
                err = await _open_quiet(ws, _setup(model, voice, lang, system=system))
                if err:
                    res["error"] = err
                else:
                    res["pcm"], res["said"], res["first_at"] = await _say(ws, text, prefix)
                    for i in range(max(0, rounds)):
                        _pcm, _said, first = await _say(ws, phrases[i % len(phrases)], prefix)
                        if first is not None:
                            res["lat"].append(first)
        except Exception as exc:
            res["error"] = f"{type(exc).__name__}: {exc}"
        if res["pcm"]:
            res["error"] = ""
            break
        if not res["error"]:
            res["error"] = "звука нет"
        if attempt == 0:
            await asyncio.sleep(2)
    return res


def _median(xs):
    import statistics
    return statistics.median(xs) if xs else None


async def _upload(R2, name: str, data: bytes, ctype: str):
    try:
        key = f"bench/gemini-voices/{name}"
        if await R2.put_object(key, data, ctype):
            return R2.presigned_url(key, 7 * 24 * 3600, filename=None if ctype.startswith("text/") else name)
    except Exception as exc:
        print(f"  (не загружено {name}: {exc})")
    return None


def _casting_page(role_key: str, role: dict, style: str, model: str, rows: list, stamp: int) -> str:
    """Одна страница раунда: номер, имя, пол, язык диктора, описание Google, почему выбран, две записи
    (кыргызская и русская фраза продавца в характере), пауза перед ответом, команда «открыть в кабинете»."""
    import html as h
    st = voice_styles.get(style) or {}
    gtitle = {"f": "жен.", "m": "муж."}
    sections = [("reference", "Эталон — уже понравились"), ("classic", "Классические голоса"),
                ("library", "Голоса библиотеки — лучшие по описанию первыми")]
    out = []
    for kind, head in sections:
        part = [r for r in rows if r["kind"] == kind]
        if not part:
            continue
        out.append(f"<h2>{h.escape(head)}</h2>")
        for r in part:
            meta = [gtitle.get(r.get("gender"), "")]
            if r.get("lang_title"):
                meta.append(f"диктор: {r['lang_title']}")
            if r.get("age"):
                meta.append(f"{r['age']} лет")
            if r.get("in_cabinet"):
                meta.append("уже в кабинете")
            lat = r.get("lat_med")
            lat_txt = "—" if lat is None else f"{lat:.2f} с"
            if lat is not None and r.get("lat_delta") is not None:
                lat_txt += f" ({'+' if r['lat_delta'] >= 0 else '−'}{abs(r['lat_delta']):.2f} к классическим)"
            players = []
            for lang, cap in (("ky", "Кыргызча"), ("ru", "Русский")):
                t = r["takes"].get(lang) or {}
                if t.get("src"):
                    players.append(f'<div class="take"><div class="cap">{cap}</div>'
                                   f'<audio controls preload="none" src="{h.escape(t["src"])}"></audio>'
                                   f'<div class="said">«{h.escape((t.get("said") or "").strip())}»</div></div>')
                else:
                    players.append(f'<div class="take"><div class="cap">{cap}</div>'
                                   f'<div class="err">не записалось: {h.escape(t.get("error") or "")}</div></div>')
            title = f'--title "{role.get("label", "")}" ' if role.get("label") else ""
            cmd = f'python scripts/gemini_voices.py --add {r["name"]} {title}--style {style}'
            out.append(
                f'<div class="row"><div class="head"><span class="num">{r["num"]}</span> <b>{h.escape(r["name"])}</b>'
                f' <span class="meta">{h.escape(" · ".join(x for x in meta if x))}</span></div>'
                f'<div class="desc">{h.escape(r.get("desc") or "")}</div>'
                + (f'<div class="why">почему: {h.escape(", ".join(r.get("why") or []))}</div>' if r.get("why") else "")
                + f'<div class="lat">Пауза перед ответом: {h.escape(lat_txt)}</div>{"".join(players)}'
                f'<code>{h.escape(cmd)}</code></div>')
    when = time.strftime("%d.%m.%Y %H:%M", time.gmtime(stamp + 6 * 3600))
    return (
        '<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex">'
        f'<title>Кастинг голосов — {h.escape(role["title"])}</title><style>'
        'body{font:16px/1.45 -apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:16px;background:#f5f7fb;color:#111;'
        'max-width:860px;margin:auto}h1{font-size:21px;margin:0 0 6px}h2{font-size:17px;margin:22px 0 8px;color:#2a5ce8}'
        '.intro{color:#444;font-size:14px;margin:0 0 6px}.row{background:#fff;border-radius:12px;padding:12px 14px;'
        'margin:0 0 12px;box-shadow:0 1px 3px #0001}.num{display:inline-block;min-width:28px;padding:1px 7px;'
        'border-radius:8px;background:#2a5ce8;color:#fff;font-weight:700;text-align:center}.head b{font-size:17px}'
        '.meta{color:#666;font-size:13px}.desc{color:#333;font-size:14px;margin:4px 0}.why{color:#777;font-size:12px}'
        '.lat{font-size:14px;margin:4px 0 6px}.take{margin:6px 0}.cap{font-size:13px;color:#2a5ce8;font-weight:600}'
        'audio{width:100%}.said{color:#666;font-size:12px}.err{color:#b00020;font-size:13px}'
        'code{display:block;font-size:12px;color:#555;background:#f1f3f8;padding:6px 8px;border-radius:6px;margin-top:6px;'
        'overflow-x:auto;white-space:nowrap}</style></head><body>'
        f'<h1>Кастинг голосов: {h.escape(role["title"])}</h1>'
        f'<p class="intro">Характер: <b>{h.escape(st.get("title", "—"))}</b> — {h.escape(st.get("hint", ""))}</p>'
        f'<p class="intro">Кыргызча: «{h.escape(voice_styles.sample(style, "ky") or "")}»<br>'
        f'Русский: «{h.escape(voice_styles.sample(style, "ru") or "")}»</p>'
        f'<p class="intro">Модель {h.escape(model)} · {h.escape(when)} (Бишкек) · пауза — медиана секунд от реплики до '
        'первого звука, на звонке она прибавляется к каждому ответу. Напишите номера голосов, которые оставить.</p>'
        f'{"".join(out)}</body></html>')


def _print_funnel(st: dict, args, show_samples: bool = False) -> None:
    """Воронка отбора кастинга: где отсеялись голоса библиотеки (и что Google пишет о голосах — для --dry)."""
    if not st:
        return
    langs = ", ".join(args.lang or []) or "любые"
    if args.region:
        langs += " · регионы " + ", ".join(args.region)
    print(f"Отбор: всего {st['total']} → не того пола {st['wrong_gender']}, другой язык {st['wrong_lang']} "
          f"(нужны: {langs}), классические / отвергнутые / эталоны {st['skipped']} → подходят по языку "
          f"{st['lang_ok']} (с описанием {st['with_text']}) → мимо по словам описания {st['negative']}"
          f"{' (из них старше предела возраста ' + str(st['too_old']) + ')' if st.get('too_old') else ''} → "
          f"в кандидаты {st['kept']}")
    # 04.12.2026: из 997 мужских голосов на ru/tr/az — 2, и оба в возрасте. В --dry всегда показываем, на каких
    # языках у библиотеки есть дикторы этого пола, — отсюда выбирать --lang
    if st["langs_seen"] and (st["lang_ok"] == 0 or show_samples):
        top = sorted(st["langs_seen"].items(), key=lambda x: -x[1])[:30]
        print("  Языки дикторов в библиотеке (этого пола): " + ", ".join(f"{k} {n}" for k, n in top)
              + " — укажите нужные через --lang")
    if show_samples and st["samples"]:
        print("  Что Google пишет о голосах (первые подходящие по языку):")
        for v in st["samples"]:
            print(f"    {v.get('name')}: язык {v.get('language_code') or '—'}, регион {v.get('region_code') or '—'}, "
                  f"персона «{v.get('persona') or '—'}», контекст «{v.get('context') or '—'}», "
                  f"высота {v.get('pitch') or '—'}, описание «{(v.get('description') or '—')[:120]}»")


async def casting(args) -> None:
    """Раунд кастинга одной командой: кандидаты роли (пол, слова описания, языки диктора) + классические + эталоны →
    каждый говорит фразу продавца по-кыргызски и по-русски в характере роли (или --style) и отвечает несколько
    коротких реплик (пауза перед ответом) → одна страница со всеми записями (R2, 7 дней)."""
    role_key = args.casting
    role = ROLES[role_key]
    if getattr(args, "age_max", None):   # «не старше N»: голоса с возрастом в описании старше — мимо совсем
        lo = (role.get("age") or (0, 200))[0]
        role = {**role, "age": (min(lo, args.age_max), args.age_max), "age_strict": True}
    style = args.style if args.style and args.style != "none" else role["style"]
    key = _key(args)
    rounds = 3 if args.rounds is None else max(0, args.rounds)
    try:
        open_names = {v["name"].lower() for v in gv.library_voices(force=True)}
    except Exception:
        open_names = set()
    skip = {n.lower() for n in role.get("exclude", ())} | {n.lower() for n in role.get("reference", ())}
    gender = {"f": "female", "m": "male"}.get(role["gender"])
    print(f"Роль: {role['title']} · характер: {voice_styles.title(style)} · языки диктора: "
          f"{', '.join(args.lang or ['любые'])}{' · регионы: ' + ', '.join(args.region) if args.region else ''}"
          f"{' · не старше ' + str(role['age'][1]) + ' лет' if role.get('age_strict') else ''}")
    library, by_gender = [], True
    try:
        library = gv.list_library(key, gender=gender, voice_type=args.type, page_size=1000, max_pages=10)
    except Exception as exc:
        print(f"  (фильтр по полу не принят: {exc}; беру всю библиотеку)")
        by_gender = False
        try:
            library = gv.list_library(key, voice_type=args.type, page_size=1000, max_pages=10)
        except Exception as exc2:
            print(f"ПРОВАЛ: библиотека голосов не получена: {exc2}")
            return
    print(f"В библиотеке голосов этого пола: {len(library)}")
    stats: dict = {}
    picked = pick_candidates(library, role, style, args.lang or [], args.region or [], args.max, skip,
                             stats=stats, trust_gender=by_gender)
    _print_funnel(stats, args, show_samples=args.dry or not picked)
    by_name = {v["name"].lower(): v for v in library}
    rows = []
    if not args.no_reference:
        for n in role.get("reference", ()):
            v = by_name.get(n.lower()) or _lookup(key, n)
            rows.append({**v, "kind": "reference", "why": ["понравился владельцу"]})
    if not args.no_classics:
        for n in role.get("classics", ()):
            rows.append({"name": n, "gender": role["gender"], "kind": "classic",
                         "description": gv.GEMINI_LIVE_VOICE_LABELS.get(n, "")})
    for n in args.also or []:
        v = by_name.get(n.lower()) or ({"name": gv.resolve(n) or n} if gv.is_classic(n) else _lookup(key, n))
        rows.append({**v, "kind": "classic" if gv.is_classic(n) else "library", "why": ["добавлен вручную"]})
    rows += [{**v, "kind": "library"} for v in picked]
    for i, r in enumerate(rows, 1):
        r["num"] = i
        r["desc"] = (r.get("description") or "").replace("\n", " ")
        r["lang_title"] = gv.LANGUAGE_TITLES.get(voice_lang(r), voice_lang(r)) if r["kind"] != "classic" else ""
        r["age"] = voice_age(r["desc"])
        r["in_cabinet"] = r["name"].lower() in open_names or r["kind"] == "classic"
    print(f"\nКандидатов: {len(rows)} (эталон {sum(r['kind'] == 'reference' for r in rows)}, классических "
          f"{sum(r['kind'] == 'classic' for r in rows)}, из библиотеки {len(picked)})")
    for r in rows:
        print(f"  {r['num']:>2}. {r['name']:<26} {r['kind']:<9} {r.get('lang_title') or '':<11} "
              f"{('очки ' + str(r['score'])) if 'score' in r else '':<8} {', '.join(r.get('why') or [])[:70]}")
        if r["kind"] != "classic":
            about = " · ".join(x for x in (r.get("persona"), r.get("context"), r.get("pitch"), r["desc"][:110]) if x)
            if about:
                print(f"      {about}")
    if args.dry:
        print("\n--dry: без записей. Уберите --dry, чтобы голоса сказали фразы.")
        return

    try:
        from backend.services.r2_storage import R2StorageService as R2
        r2_ok = R2.objects_available()
    except Exception:
        R2, r2_ok = None, False
    stamp = int(time.time())
    folder = os.path.join(args.out, f"casting-{role_key}-{stamp}")
    os.makedirs(folder, exist_ok=True)
    texts = {lang: voice_styles.sample(style, lang) for lang in ("ky", "ru")}
    sem = asyncio.Semaphore(max(1, args.parallel))
    done = [0]

    async def one(r):
        async with sem:
            r["takes"] = {}
            for lang in ("ky", "ru"):
                t = await _cast_take(key, args.model, r["name"], lang, style, texts[lang], rounds if lang == "ky" else 0,
                                     role.get("gender", ""))
                if t["pcm"]:
                    name = f"{r['num']:02d}-{r['name']}-{lang}.wav"
                    data = _wav(t["pcm"])
                    with open(os.path.join(folder, name), "wb") as f:
                        f.write(data)
                    t["src"] = (await _upload(R2, f"casting-{role_key}-{stamp}/{name}", data, "audio/wav")
                                if r2_ok else None) or name
                r["takes"][lang] = {k: v for k, v in t.items() if k != "pcm"}
            # пауза — по коротким репликам (как ответы на звонке); без них — по первым звукам двух фраз
            lats = r["takes"]["ky"].get("lat") or [t.get("first_at") for t in r["takes"].values()
                                                     if t.get("first_at") is not None]
            r["lat_med"] = _median(lats)
            done[0] += 1
            ok = [l for l in ("ky", "ru") if r["takes"][l].get("src")]
            print(f"  [{done[0]}/{len(rows)}] {r['num']:>2}. {r['name']:<26} записи: {', '.join(ok) or 'нет'}"
                  + (f", пауза {r['lat_med']:.2f} с" if r["lat_med"] is not None else "")
                  + "".join(f"  ({l}: {r['takes'][l]['error']})" for l in ("ky", "ru") if r["takes"][l].get("error")))

    print(f"\nЗаписываю: по {1 + rounds} реплики по-кыргызски и 1 по-русски на голос, параллельно {args.parallel} …")
    await asyncio.gather(*(one(r) for r in rows))
    base = _median([r["lat_med"] for r in rows if r["kind"] == "classic" and r.get("lat_med") is not None])
    for r in rows:
        r["lat_delta"] = (r["lat_med"] - base) if (base is not None and r.get("lat_med") is not None) else None
    page = _casting_page(role_key, role, style, args.model, rows, stamp)
    page_name = f"casting-{role_key}-{stamp}.html"
    with open(os.path.join(folder, page_name), "w", encoding="utf-8") as f:
        f.write(page)
    summary = [{k: r.get(k) for k in ("num", "name", "kind", "gender", "lang_title", "age", "score", "why",
                                       "lat_med", "lat_delta", "desc")} for r in rows]
    with open(os.path.join(folder, "summary.json"), "w", encoding="utf-8") as f:
        json.dump({"role": role_key, "style": style, "model": args.model, "voices": summary}, f,
                  ensure_ascii=False, indent=1)
    url = await _upload(R2, f"casting-{role_key}-{stamp}/{page_name}", page.encode("utf-8"),
                        "text/html; charset=utf-8") if r2_ok else None
    print("\nПауза перед ответом (медиана, с):")
    for r in sorted(rows, key=lambda x: (x.get("lat_med") is None, x.get("lat_med") or 0)):
        d = r.get("lat_delta")
        print(f"  {r['num']:>2}. {r['name']:<26} "
              + ("—" if r.get("lat_med") is None else f"{r['lat_med']:.2f}")
              + (f"  ({'+' if d >= 0 else '−'}{abs(d):.2f} к классическим)" if d is not None else ""))
    ok = sum(1 for r in rows if any((r["takes"].get(l) or {}).get("src") for l in ("ky", "ru")))
    print(f"\nГолосов с записями: {ok} из {len(rows)}.")
    print(f"Страница кастинга (7 дней): {url}" if url else f"Страница: {os.path.join(folder, page_name)} "
          "(R2 недоступен — скачайте папку целиком)")


# ====================================================================== проверка пола голоса (04.12.2026)
# Владелец на кастинге девушек услышал мужские голоса. Проверка без ушей: высота голоса (основной тон, медиана по
# звонким кускам) — у мужчин обычно 85–140 Гц, у женщин 150–300 Гц. Голос говорит фразу двумя способами передачи
# (prebuiltVoiceConfig.voiceName — как на звонке, и voiceConfig.voice), рядом — классические Kore (жен.) и Puck (муж.).
CHECK_TEXT = "Здравствуйте! Это проверка голоса. Раз, два, три, четыре, пять."
CHECK_FIELDS = (("name", "prebuiltVoiceConfig.voiceName"), ("voice", "voiceConfig.voice"))


def pitch_hz(pcm: bytes, rate: int = 24000):
    """Основной тон речи, Гц (медиана по звонким кадрам 40 мс, автокорреляция 70–400 Гц) или None."""
    import numpy as np
    x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype=np.int16).astype(np.float32)
    frame, hop = int(rate * 0.04), int(rate * 0.02)
    if x.size < frame * 10:
        return None
    lo, hi = int(rate / 400), int(rate / 70)
    starts = range(0, x.size - frame, hop)
    rms = np.array([np.sqrt(np.mean((x[i:i + frame] - x[i:i + frame].mean()) ** 2)) for i in starts])
    gate = max(200.0, 0.3 * float(np.percentile(rms, 90)))
    f0 = []
    for i, e in zip(starts, rms):
        if e < gate:
            continue
        fr = x[i:i + frame] - x[i:i + frame].mean()
        ac = np.correlate(fr, fr, "full")[frame - 1:]
        if ac[0] <= 0:
            continue
        k = int(np.argmax(ac[lo:hi])) + lo
        if ac[k] / ac[0] >= 0.45:
            f0.append(rate / k)
    return float(np.median(f0)) if len(f0) >= 8 else None


def pitch_gender(hz) -> str:
    if hz is None:
        return "не ясно"
    # замер на голосах OpenAI с известным полом: мужские 94–124 Гц, женские 161–200 Гц
    return "женский" if hz >= 150 else ("мужской" if hz <= 140 else "не ясно")


def _raw_library(key: str, gender: str) -> list:
    import httpx
    out, token = [], None
    for _ in range(10):
        q = {"page_size": 1000, "type": "prebuilt", "gender": gender}
        if token:
            q["page_token"] = token
        r = httpx.get(gv.VOICES_URL, params=q, headers={"x-goog-api-key": key}, timeout=30)
        r.raise_for_status()
        data = r.json() or {}
        out += [v for v in (data.get("voices") or []) if isinstance(v, dict)]
        token = data.get("nextPageToken") or data.get("next_page_token")
        if not token:
            break
    return out


async def _check_take(key: str, model: str, voice: str, field: str, lang: str = "ru", system: str = "",
                      text: str = CHECK_TEXT, prefix: str = "") -> dict:
    import websockets
    res = {"hz": None, "error": "", "said": ""}
    try:
        async with websockets.connect(f"{WS_URL}?key={key}", max_size=15 * 1024 * 1024, open_timeout=20) as ws:
            err = await _open_quiet(ws, _setup(model, voice, lang, field=field, system=system))
            if err:
                res["error"] = err[:160]
                return res
            pcm, res["said"], _first = await _say(ws, text, prefix or SAMPLE_PROMPTS["ru"][1])
            res["hz"] = pitch_hz(pcm) if pcm else None
            if not pcm:
                res["error"] = "звука нет"
    except Exception as exc:
        res["error"] = f"{type(exc).__name__}: {exc}"[:160]
    return res


async def voice_check(args) -> None:
    key = _key(args)
    names = list(dict.fromkeys(list(args.voice_check) + ["Kore", "Puck"]))
    lib = {}
    for g in ("female", "male"):
        try:
            lib[g] = _raw_library(key, g)
        except Exception as exc:
            print(f"Библиотека ({g}) не прочиталась: {exc}")
            lib[g] = []
    ids = {g: {str(gv._field(v, "id") or gv._field(v, "name") or "").replace("voices/", "").lower() for v in vs}
           for g, vs in lib.items()}
    both = sorted(ids["female"] & ids["male"])
    print(f"Библиотека: женских {len(lib['female'])}, мужских {len(lib['male'])}; "
          f"одинаковых имён у женских и мужских: {len(both)}" + (f" (например: {', '.join(both[:8])})" if both else ""))
    if lib["female"]:
        print("Поля голоса у Google (первый женский): " + json.dumps(lib["female"][0], ensure_ascii=False)[:700])
    for n in names:
        for g in ("female", "male"):
            for v in lib[g]:
                if str(gv._field(v, "id") or gv._field(v, "name") or "").replace("voices/", "").lower() == n.lower():
                    print(f"  {n} в списке {g}: " + json.dumps(v, ensure_ascii=False)[:400])

    expect = {}
    for g in ("female", "male"):
        for n in names:
            if n.lower() in ids[g]:
                expect.setdefault(n, set()).add(g)
    expect.setdefault("Kore", {"female"})
    expect.setdefault("Puck", {"male"})

    style = getattr(args, "style", None)
    if style and style != "none":
        # как на кастинге: кыргызская фраза продавца в характере style — без строки пола и со строкой пола
        modes = (("old", "кастинг как был"), ("new", "кастинг + пол диктора"))
        print(f"\nПроверяю высоту голоса ({args.model}) на подсказке кастинга, характер «{voice_styles.title(style)}» …")
    else:
        modes = CHECK_FIELDS
        print(f"\nПроверяю высоту голоса ({args.model}): каждый голос говорит фразу двумя способами …")
    sem = asyncio.Semaphore(max(1, args.parallel))

    async def one(n, mode):
        async with sem:
            if mode in ("old", "new"):
                g = {"female": "f", "male": "m"}.get(next(iter(expect.get(n, ())), ""), "")
                system, prefix = _casting_system("ky", style, g if mode == "new" else "")
                return n, mode, await _check_take(key, args.model, n, "name", "ky", system,
                                                  voice_styles.sample(style, "ky"), prefix)
            return n, mode, await _check_take(key, args.model, n, mode)

    results = await asyncio.gather(*(one(n, m) for n in names for m, _ in modes))
    by = {(n, f): r for n, f, r in results}
    wrong = []
    for n in names:
        want = "/".join({"female": "женский", "male": "мужской"}[g] for g in sorted(expect.get(n, ()))) or "?"
        cells = []
        for f, title in modes:
            r = by[(n, f)]
            cells.append(f"{title}: " + (f"ошибка — {r['error']}" if r["error"] else
                                         f"{r['hz']:.0f} Гц → {pitch_gender(r['hz'])}" if r["hz"] else "высота не ясна"))
        print(f"  {n:24} по списку Google {want:9} | " + " | ".join(cells))
        got = {pitch_gender(by[(n, f)]["hz"]) for f, _ in modes if by[(n, f)]["hz"]}
        if len(expect.get(n, ())) == 1 and got & ({"женский", "мужской"} - {want}):
            wrong.append(n)
    if wrong:
        print("\nНе тем полом звучат: " + ", ".join(wrong) + " — " + ("подсказка кастинга уводит голос в другой пол."
                                                                   if style and style != "none" else
                                                                   "Google озвучивает имя не тем голосом."))
    else:
        print("\nИтог: все голоса звучат своим полом.")


def print_roles() -> None:
    print("Роли (--casting РОЛЬ):")
    for k, r in ROLES.items():
        print(f"  {k:<15} {r['title']}  · характер по умолчанию: {voice_styles.title(r['style'])}")
    print("\nХарактеры (--style КЛЮЧ, и при --add):")
    for k, st in voice_styles.STYLES.items():
        print(f"  {k:<10} {st['title']:<22} {st['hint'][:90]}…")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key", default="")
    ap.add_argument("--find", action="store_true", help="искать голоса в библиотеке Google")
    ap.add_argument("--lang", action="append", help="язык BCP-47 (ky, ru, kk …); можно несколько раз")
    ap.add_argument("--gender", choices=["female", "male", "neutral", "f", "m"])
    ap.add_argument("--search", help="подстрока в имени или описании голоса")
    ap.add_argument("--accent")
    ap.add_argument("--region", action="append", help="регион ISO 3166-1 (KG, KZ, UZ, RU, TR …); можно несколько раз")
    ap.add_argument("--stats", action="store_true", help="сводка библиотеки: языки, регионы, близкие к нам голоса")
    ap.add_argument("--type", default="prebuilt", help="prebuilt (по умолчанию) | replicated | prompted")
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--sample", nargs="+", metavar="NAME", help="озвучить фразу этими голосами (одна страница со всеми)")
    ap.add_argument("--prompts", help="подсказка диктору через запятую: ru (по-русски, по умолчанию), ky (по-кыргызски), "
                                      "accent (по-кыргызски + бишкекское произношение)")
    ap.add_argument("--codes", help="языки голоса через запятую для сравнения, напр. ky,ky-KG,kk,none (по умолчанию --lang)")
    ap.add_argument("--text")
    ap.add_argument("--latency", nargs="+", metavar="NAME", help="замерить задержку ответа этих голосов")
    ap.add_argument("--voice-check", nargs="+", metavar="NAME",
                    help="мужской или женский голос реально звучит (по высоте голоса), два способа передать голос")
    ap.add_argument("--rounds", type=int, default=None,
                    help="коротких реплик на голос: --latency (по умолчанию 6), --casting (по умолчанию 3)")
    ap.add_argument("--casting", choices=sorted(ROLES), metavar="РОЛЬ",
                    help="раунд кастинга: кандидаты роли говорят фразу продавца ky + ru, пауза, одна страница "
                         "(роли и характеры: --roles)")
    ap.add_argument("--style", choices=voice_styles.keys() + ["none"], metavar="ХАРАКТЕР",
                    help="характер голоса (стиль общения): в кастинге — манера фразы, в --add — характер на звонке")
    ap.add_argument("--roles", action="store_true", help="роли кастинга и характеры голосов")
    ap.add_argument("--also", nargs="+", metavar="NAME", help="кастинг: добавить эти голоса к кандидатам")
    ap.add_argument("--no-classics", action="store_true", help="кастинг: без классических голосов")
    ap.add_argument("--no-reference", action="store_true", help="кастинг: без эталонов (уже одобренных голосов)")
    ap.add_argument("--dry", action="store_true", help="кастинг: только список кандидатов, без записей")
    ap.add_argument("--age-max", type=int, default=None,
                    help="кастинг: не старше N лет (по возрасту в описании Google; без возраста — остаётся)")
    ap.add_argument("--parallel", type=int, default=3, help="кастинг: сколько голосов записывать одновременно")
    ap.add_argument("--model", default=os.getenv("GEMINI_LIVE_MODEL", "gemini-4-live"))
    ap.add_argument("--out", default="/tmp/gemini-voices")
    ap.add_argument("--add", nargs="+", metavar="NAME")
    ap.add_argument("--title")
    ap.add_argument("--auto", metavar="LANG")
    ap.add_argument("--max", type=int, default=12)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--refresh", action="store_true",
                    help="дописать пол, язык и описание открытым голосам библиотеки, у которых их нет")
    ap.add_argument("--disable", nargs="+", metavar="NAME")
    args = ap.parse_args()
    if args.gender in ("f", "m"):
        args.gender = {"f": "female", "m": "male"}[args.gender]

    if args.roles:
        print_roles()
    elif args.casting:
        asyncio.run(casting(args))
    elif args.stats:
        stats(args)
    elif args.find:
        find(args)
    elif args.sample:
        asyncio.run(sample(args))
    elif args.voice_check:
        asyncio.run(voice_check(args))
    elif args.latency:
        if args.rounds is None:
            args.rounds = 6
        asyncio.run(latency(args))
    elif args.add:
        add(args, args.add)
    elif args.auto:
        auto(args)
    elif args.refresh:
        refresh(args)
    elif args.list:
        list_open()
    elif args.disable:
        disable(args.disable)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
