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
    python scripts/gemini_voices.py --add NAME [NAME …]            # открыть владельцам (данные голоса — из библиотеки)
    python scripts/gemini_voices.py --add NAME --title "Айзада — Бишкек" --gender f
    python scripts/gemini_voices.py --auto ky --max 12             # открыть все кыргызские голоса (до 12)
    python scripts/gemini_voices.py --list                         # открытые голоса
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
import sys
import time
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import backend.core.config  # noqa: F401,E402  — первым: иначе цикл импортов backend.core ↔ backend.db

from backend.services import gemini_voices as gv  # noqa: E402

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
        try:
            voices = gv.list_library(key, language_code=lang, gender=args.gender, search=args.search,
                                     accent=args.accent, voice_type=args.type, region_code=args.region)
        except Exception as exc:
            print(f"ПРОВАЛ: {exc}")
            continue
        print(f"\nЯзык {lang or 'любой'}{', регион ' + args.region if args.region else ''}: голосов {len(voices)}"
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


def _lookup(key: str, name: str) -> dict:
    """Данные голоса из библиотеки по имени (поиск по имени; точное совпадение — первым)."""
    try:
        for v in gv.list_library(key, search=name, voice_type="", max_pages=3):
            if v["name"].lower() == name.lower():
                return v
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
            if gv.is_classic(name):
                print(f"  {name}: классический голос — уже есть в кабинете")
                continue
            v = _lookup(key, name)
            row = db.query(GeminiLibraryVoice).filter(GeminiLibraryVoice.voice_name.ilike(v["name"])).first()
            if row is None:
                row = GeminiLibraryVoice(voice_name=v["name"])
                db.add(row)
            row.title = args.title or row.title or v.get("title") or None
            row.gender = (args.gender or "")[:1].lower() or v.get("gender") or row.gender or None
            row.language_code = v.get("language_code") or row.language_code
            row.accent = v.get("accent") or row.accent
            row.description = v.get("description") or row.description
            row.active = True
            print(f"  открыт: {_line({**v, 'title': row.title, 'gender': row.gender})}")
        db.commit()
    finally:
        db.close()
    gv.invalidate()
    print("Готово: в кабинете голоса появятся в течение минуты (Voksy Live Go → голос).")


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
            print(("  " if r.active else "  [скрыт] ") + _line({"name": r.voice_name, "title": r.title or "",
                  "gender": r.gender, "language_code": r.language_code, "accent": r.accent,
                  "description": r.description}))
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


def _setup(model: str, voice: str, lang: str, prompt: str = "ru") -> dict:
    speech = {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice}}}
    if lang and lang.lower() not in ("none", "off"):
        speech["languageCode"] = lang
    return {"model": f"models/{model}",
            "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": speech},
            "systemInstruction": {"parts": [{"text": SAMPLE_PROMPTS.get(prompt, SAMPLE_PROMPTS["ru"])[0]}]},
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


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--key", default="")
    ap.add_argument("--find", action="store_true", help="искать голоса в библиотеке Google")
    ap.add_argument("--lang", action="append", help="язык BCP-47 (ky, ru, kk …); можно несколько раз")
    ap.add_argument("--gender", choices=["female", "male", "neutral", "f", "m"])
    ap.add_argument("--search", help="подстрока в имени или описании голоса")
    ap.add_argument("--accent")
    ap.add_argument("--region", help="регион ISO 3166-1 (KG, KZ, UZ, RU, TR …)")
    ap.add_argument("--stats", action="store_true", help="сводка библиотеки: языки, регионы, близкие к нам голоса")
    ap.add_argument("--type", default="prebuilt", help="prebuilt (по умолчанию) | replicated | prompted")
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--sample", nargs="+", metavar="NAME", help="озвучить фразу этими голосами (одна страница со всеми)")
    ap.add_argument("--prompts", help="подсказка диктору через запятую: ru (по-русски, по умолчанию), ky (по-кыргызски), "
                                      "accent (по-кыргызски + бишкекское произношение)")
    ap.add_argument("--codes", help="языки голоса через запятую для сравнения, напр. ky,ky-KG,kk,none (по умолчанию --lang)")
    ap.add_argument("--text")
    ap.add_argument("--latency", nargs="+", metavar="NAME", help="замерить задержку ответа этих голосов")
    ap.add_argument("--rounds", type=int, default=6, help="реплик на голос для --latency")
    ap.add_argument("--model", default=os.getenv("GEMINI_LIVE_MODEL", "gemini-4-live"))
    ap.add_argument("--out", default="/tmp/gemini-voices")
    ap.add_argument("--add", nargs="+", metavar="NAME")
    ap.add_argument("--title")
    ap.add_argument("--auto", metavar="LANG")
    ap.add_argument("--max", type=int, default=12)
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--disable", nargs="+", metavar="NAME")
    args = ap.parse_args()
    if args.gender in ("f", "m"):
        args.gender = {"f": "female", "m": "male"}[args.gender]

    if args.stats:
        stats(args)
    elif args.find:
        find(args)
    elif args.sample:
        asyncio.run(sample(args))
    elif args.latency:
        asyncio.run(latency(args))
    elif args.add:
        add(args, args.add)
    elif args.auto:
        auto(args)
    elif args.list:
        list_open()
    elif args.disable:
        disable(args.disable)
    else:
        ap.print_help()


if __name__ == "__main__":
    main()
