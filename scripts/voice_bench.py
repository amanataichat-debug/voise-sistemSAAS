#!/usr/bin/env python3
"""Стенд голоса GPT-Live: один и тот же тест-звонок на разных голосах — запись для сравнения на слух и разбора.

Запуск в Render Shell (там есть сеть до GPT-Live, база со своими голосами и R2):

    python scripts/voice_bench.py --voices aizhan,aizhan2,sezim,sezim2,kamila,kamila2

Клиент — реплики сценария (русский → просьба о кыргызском → кыргызский), озвученные OpenAI TTS, идут в живую
сессию GPT-Live как телефонный звук (G.711 8 кГц, как на линии O!), в реальном времени; после каждой — тишина,
пока агент не договорит. Агент собирается тем же OpenAILiveClient и тем же слоем платформы, что на звонке;
промпт: «ЧТО ТЫ ЗНАЕШЬ НАИЗУСТЬ» + VOICE_AGENT_PROMPT_BASE + scripts/voice_bench/sales_demo.txt + контекст.
На каждый голос: mix.wav (оба), agent.wav (только агент), replies.json (реплики с временем и текстом);
с R2 — выгрузка в bench/<время>/<голос>/ и ссылки на 7 дней (их можно отдать на разбор:
python scripts/voice_listen.py agent.wav --replies replies.json --lang ky).
"""
import argparse
import asyncio
import audioop
import base64
import json
import os
import sys
import time
import types
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import requests  # noqa: E402

import backend.core.config  # noqa: E402,F401  (первым: иначе циклический импорт, см. CLAUDE.md)
from backend.core.config import settings  # noqa: E402
import backend.services.live_voices as live_voices  # noqa: E402
import backend.websockets.live_client as lc  # noqa: E402

RATE = 8000
FRAME = RATE // 50 * 2  # 20 мс PCM16
KEY = os.getenv("OPENAI_API_KEY") or getattr(settings, "OPENAI_API_KEY", "") or "proxy-injected"

SCENARIO = [
    "Алло.",
    "Да, нормально. Слушай, у меня суши-кафе, звонков много, ребята не успевают всем отвечать.",
    "А сколько это стоит?",
    "Хм, дороговато, честно говоря.",
    "Давай лучше на кыргызском поговорим.",
    "Жакшы. Менеджерлерибиз бар, бирок кечинде баарына жооп бере алышпайт.",
    "Ха-ха, сен чын эле роботсуңбу? Адамдай сүйлөйт экенсиң.",
    "Макул, ойлонуп көрөйүн. Ссылканы ватсапка жибер.",
]
CLIENT_STYLE = ("Обычный мужчина 35 лет из Бишкека говорит по телефону, разговорно и спокойно, без дикторской "
                "подачи. По-кыргызски — родной бишкекский кыргызский.")
KNOWLEDGE = ("ЧТО ТЫ ЗНАЕШЬ НАИЗУСТЬ\nТарифы Вокси: Старт — 7 500 сом в месяц (агент отвечает на входящие звонки и "
             "переписку). Profi — 12 500 сом в месяц (ещё сам обзванивает базу, перезванивает, дожимает). Минута "
             "звонка — около 5,5 сом входящий, 6,5 сом исходящий. Разовой платы за подключение нет. Регистрация на "
             "сайте, ссылку присылаем в ватсап.")
CONTEXT = ("[Контекст звонка] Входящий звонок. Звонит Аслан, владелец суши-кафе в Бишкеке; раньше писал в ватсап, "
           "интересовался агентом.")


def tts(text: str) -> bytes:
    r = requests.post("https://api.openai.com/v1/audio/speech", headers={"Authorization": f"Bearer {KEY}"},
                      json={"model": "gpt-4o-mini-tts", "voice": "ash", "input": text, "instructions": CLIENT_STYLE,
                            "response_format": "pcm"}, timeout=120)
    r.raise_for_status()
    return audioop.ratecv(r.content, 2, 1, 24000, RATE, None)[0]


def wav(pcm: bytes) -> bytes:
    import io
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


def place(track: bytearray, at_sec: float, pcm: bytes) -> None:
    pos = int(at_sec * RATE) * 2
    if len(track) < pos + len(pcm):
        track.extend(b"\x00" * (pos + len(pcm) - len(track)))
    track[pos:pos + len(pcm)] = audioop.add(bytes(track[pos:pos + len(pcm)]), pcm, 2)


def build_prompt(owner_file: str) -> str:
    from backend.services.agent_prompts import VOICE_AGENT_PROMPT_BASE
    return "\n\n".join((KNOWLEDGE, VOICE_AGENT_PROMPT_BASE, open(owner_file).read().strip(), CONTEXT))


def split_replies(agent: bytes, words: list) -> list:
    """Реплики агента — куски звука, разделённые паузой ≥ 0,7 с; текст — из транскрипта модели по времени."""
    reps, cur, quiet = [], None, 0
    step = int(0.02 * RATE) * 2
    for i in range(0, len(agent), step):
        t = i / 2 / RATE
        if audioop.rms(agent[i:i + step], 2) > 150:
            if cur is None:
                cur = [t, t]
            cur[1], quiet = t + 0.02, 0
        elif cur is not None:
            quiet += 1
            if quiet * 0.02 >= 0.7:
                reps.append(cur)
                cur = None
    if cur:
        reps.append(cur)
    return [{"start": round(s, 2), "end": round(e, 2),
             "text": "".join(w for tt, w in words if s - 0.5 <= tt <= e + 0.8).strip()} for s, e in reps]


async def bench_one(voice: str, prompt: str, turns: list, a) -> dict:
    card = types.SimpleNamespace(id="bench", user_id=0, system_prompt=prompt, functions={}, voice=None,
                                 greeting_message=None, language=a.lang)
    client = lc.OpenAILiveClient(KEY, card, f"bench-{int(time.time())}", voice_override=voice, telephony=True,
                                 audio_codec="pcmu", greeting=a.greeting)
    if a.model:
        client.model = a.model
    if not await client.connect():
        return {"voice": voice, "error": "GPT-Live не открылся"}
    print(f"[{voice}] сессия {client.model}, голос {client.voice}, слой {client.prompt_style}", flush=True)
    if voice != client.voice or client.voice_fallback_reason:
        print(f"[{voice}] ВНИМАНИЕ: звучит {client.voice} ({client.voice_fallback_reason})", flush=True)

    t0 = time.monotonic()
    mix, agent = bytearray(), bytearray()
    out_q: asyncio.Queue = asyncio.Queue()
    st = {"agent_end": 0.0, "last_audio": None, "words": [], "stop": False}

    async def feeder():
        silence, nxt = b"\x00" * FRAME, time.monotonic()
        while not st["stop"]:
            frame = silence
            if not out_q.empty():
                frame = out_q.get_nowait()
                place(mix, time.monotonic() - t0, frame)
            await client.send_audio(frame)
            nxt += 0.02
            await asyncio.sleep(max(0, nxt - time.monotonic()))

    async def reader():
        async for ev in client.receive_events():
            et = ev.get("type")
            if et == "session.output_audio.delta":
                pcm = base64.b64decode(client.decode_output_b64(ev.get("delta") or ""))
                at = max(time.monotonic() - t0, st["agent_end"])
                place(mix, at, pcm)
                place(agent, at, pcm)
                st["agent_end"] = at + len(pcm) / 2 / RATE
                st["last_audio"] = time.monotonic()
            elif et == "session.output_transcript.delta":
                st["words"].append((time.monotonic() - t0, ev.get("delta") or ""))
            if st["stop"]:
                break

    async def wait_reply(max_wait=25.0):
        start = time.monotonic()
        while time.monotonic() - start < max_wait:
            await asyncio.sleep(0.1)
            la = st["last_audio"]
            if la and la > start - 0.05 and time.monotonic() > t0 + st["agent_end"] + 1.3:
                return

    tasks = [asyncio.create_task(feeder()), asyncio.create_task(reader())]
    try:
        await wait_reply(12)  # приветствие
        for text, pcm in zip(SCENARIO, turns):
            print(f"[{voice}] клиент: {text}", flush=True)
            for i in range(0, len(pcm), FRAME):
                out_q.put_nowait(pcm[i:i + FRAME].ljust(FRAME, b"\x00"))
            while not out_q.empty():
                await asyncio.sleep(0.05)
            await wait_reply()
    finally:
        st["stop"] = True
        await asyncio.sleep(0.3)
        for t in tasks:
            t.cancel()
        try:
            await client.close(timeout=3)
        except Exception:
            pass

    replies = split_replies(bytes(agent), st["words"])
    meta = {"voice": voice, "sounded": client.voice, "model": client.model, "layer": client.prompt_style,
            "replies": replies, "transcript": "".join(w for _, w in st["words"])}
    out = os.path.join(a.out, voice)
    os.makedirs(out, exist_ok=True)
    files = {"mix.wav": wav(bytes(mix)), "agent.wav": wav(bytes(agent)),
             "replies.json": json.dumps(meta, ensure_ascii=False, indent=1).encode()}
    for name, data in files.items():
        with open(os.path.join(out, name), "wb") as f:
            f.write(data)
    meta["links"] = await upload(a.stamp, voice, files)
    return meta


async def upload(stamp: str, voice: str, files: dict) -> dict:
    try:
        from backend.services.r2_storage import R2StorageService as R2
        if not R2.objects_available():
            return {}
    except Exception:
        return {}
    links = {}
    for name, data in files.items():
        key = f"bench/{stamp}/{voice}/{name}"
        ctype = "audio/wav" if name.endswith(".wav") else "application/json"
        if await R2.put_object(key, data, ctype):
            links[name] = R2.presigned_url(key, 7 * 24 * 3600, filename=f"{voice}-{name}")
    return links


async def run(a) -> None:
    os.makedirs(a.out, exist_ok=True)
    if a.voice_ids:  # без базы (локально): key=voice_…,key2=voice_…
        reg = [{"key": k, "voice_id": v, "title": k, "gender": "f", "description": ""}
               for k, v in (x.split("=", 1) for x in a.voice_ids.split(","))]
        live_voices.set_cache(reg)
    if a.lean:
        lc.LIVE_PROMPT_STYLE = "lean"
    prompt = build_prompt(a.prompt_file)
    print("Озвучиваю реплики клиента…", flush=True)
    turns = [tts(t) for t in SCENARIO]
    results = []
    for voice in [v.strip().lower() for v in a.voices.split(",") if v.strip()]:
        results.append(await bench_one(voice, prompt, turns, a))
    print("\n=== Итог ===")
    for r in results:
        if r.get("error"):
            print(f"{r['voice']}: {r['error']}")
            continue
        print(f"{r['voice']}: звучит {r['sounded']}, {r['model']}, реплик агента {len(r['replies'])}")
        for name, url in (r.get("links") or {}).items():
            print(f"   {name}: {url}")
    if not any(r.get("links") for r in results):
        print(f"Файлы: {a.out}/<голос>/ (R2 не настроен — ссылок нет)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--voices", required=True, help="через запятую: aizhan,aizhan2,cedar…")
    ap.add_argument("--voice-ids", help="без базы: key=voice_…,key2=voice_…")
    ap.add_argument("--prompt-file", default=os.path.join(ROOT, "scripts", "voice_bench", "sales_demo.txt"))
    ap.add_argument("--greeting", default="Саламатсызбы! Это Вокси. Слушаю вас.")
    ap.add_argument("--lang", default="ky")
    ap.add_argument("--model", default=None, help="например gpt-live-1 (по умолчанию LIVE_MODEL)")
    ap.add_argument("--lean", action="store_true", help="короткий слой платформы")
    ap.add_argument("--out", default="/tmp/voice_bench")
    a = ap.parse_args()
    a.stamp = time.strftime("%Y%m%d-%H%M%S")
    asyncio.run(run(a))


if __name__ == "__main__":
    main()
