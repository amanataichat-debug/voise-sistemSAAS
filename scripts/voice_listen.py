#!/usr/bin/env python3
"""«Слушаем» запись звонка агента: как он говорит, а не только что.

    python scripts/voice_listen.py call.mp3 [--agent B] [--lang ky] [--out /tmp/listen]

1. Разметка по говорящим и времени: OpenAI gpt-4o-transcribe-diarize.
2. Агент = говорящий с наибольшим временем речи (или --agent).
3. Реплики агента кусками ≤ 75 с → модель, понимающая звук (gpt-audio, --model): ударения, окончания,
   акцент, книжные слова, «робот» в интонации, латиница, смех и поддакивания — со ссылкой на реплику и слово.
4. Замеры звука (Praat / parselmouth): темп, высота голоса и её разброс (ровная = «робот»), паузы.
5. Отчёт report.md + report.json в --out.

Ключ: OPENAI_API_KEY (в облачной сессии его подставляет прокси — достаточно заглушки).
"""
import argparse
import base64
import io
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import wave

import requests

API = "https://api.openai.com/v1"
KEY = os.getenv("OPENAI_API_KEY") or "proxy-injected"
HDR = {"Authorization": f"Bearer {KEY}"}
SR = 16000
CHUNK_SEC = 75.0

RUBRIC = """Ты — фонетист и тренер телефонных продаж, носитель русского и бишкекского кыргызского.
Слушаешь реплики ГОЛОСОВОГО ИИ-АГЕНТА из реального звонка (телефонная линия 8 кГц). Реплики идут подряд,
между ними короткая тишина; их номера и черновой текст — ниже. Черновик часто ошибается (кыргызский
пишет казахскими буквами, путает слова) — СУДИ ТОЛЬКО ПО ЗВУКУ: ошибка черновика — не ошибка агента.
Если реплику, похоже, говорит не агент (другой голос), пропусти её и отметь в summary.
Тип other — только если ни один другой не подходит.

Оцени именно ЗВУЧАНИЕ, как услышал бы живой собеседник из Бишкека:
- stress — ударение не на том слоге;
- ending — окончание проглочено, оборвано или сказано неестественно / «по-роботски»;
- accent — иностранный (английский, русский в кыргызской речи и т.п.) акцент, неродное произношение звуков (ө, ү, ң, ы, қ/к, г);
- bookish — книжное, литературное слово там, где в Бишкеке говорят проще (дай разговорную замену);
- intonation — ровная / механическая интонация, неестественная мелодия фразы, вопрос не звучит как вопрос;
- pace — неестественный темп, паузы посреди слова или фразы;
- latin — неверно прочитанная латиница / бренды / аббревиатуры;
- grammar — ошибка в форме слова (падеж, окончание, согласование);
- other — что-то ещё режет слух.
И отметь живое: смех, улыбка в голосе, поддакивания, эмоции.

Верни ТОЛЬКО JSON без пояснений:
{"issues": [{"seg": <номер реплики>, "word": "<слово или фраза как прозвучало>", "type": "<тип>",
             "note": "<что не так, коротко>", "better": "<как должно звучать / разговорная замена>"}],
 "segments": [{"seg": <номер>, "language": "ru|ky|mixed|other", "naturalness": <1-5>, "warmth": <1-5>}],
 "alive": {"laughs": <число>, "backchannels": <число>, "emotions": "<коротко>"},
 "summary": "<3-5 фраз: как звучит агент, главное, что править>"}
Если ошибок нет — пустой список issues. Не выдумывай ошибок, которых не слышно."""


def to_wav(path: str) -> bytes:
    return subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
                          check=True, capture_output=True).stdout


def wav_bytes(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm)
    return buf.getvalue()


def cut(pcm: bytes, start: float, end: float) -> bytes:
    a, b = int(start * SR) * 2, int(end * SR) * 2
    return pcm[a:b]


def diarize(path: str, lang: str) -> list:
    with open(path, "rb") as f:
        data = {"model": "gpt-4o-transcribe-diarize", "response_format": "diarized_json",
                "chunking_strategy": "auto"}
        if lang in ("ru", "ky"):
            data["language"] = lang
        r = requests.post(f"{API}/audio/transcriptions", headers=HDR, data=data,
                          files={"file": (os.path.basename(path), f)}, timeout=300)
    if r.status_code >= 400 and "language" in data:  # язык не принят — без подсказки
        with open(path, "rb") as f:
            data.pop("language")
            r = requests.post(f"{API}/audio/transcriptions", headers=HDR, data=data,
                              files={"file": (os.path.basename(path), f)}, timeout=300)
    r.raise_for_status()
    segs = r.json().get("segments") or []
    return [{"speaker": s.get("speaker"), "start": float(s["start"]), "end": float(s["end"]),
             "text": (s.get("text") or "").strip()} for s in segs if s.get("end", 0) > s.get("start", 0)]


def acoustics(pcm: bytes, text: str) -> dict:
    import numpy as np
    import parselmouth
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float64) / 32768.0
    dur = len(x) / SR
    out = {"dur": round(dur, 2), "words_per_sec": round(len(text.split()) / dur, 2) if dur else 0}
    if dur < 0.6:
        return out
    snd = parselmouth.Sound(x, sampling_frequency=SR)
    f0 = snd.to_pitch(time_step=0.01, pitch_floor=70, pitch_ceiling=450).selected_array["frequency"]
    f0 = f0[f0 > 0]
    if len(f0) > 10:
        st = 12 * np.log2(f0 / np.median(f0))
        out.update(pitch_hz=round(float(np.median(f0))), pitch_range_st=round(float(np.percentile(st, 95)
                   - np.percentile(st, 5)), 1), pitch_sd_st=round(float(np.std(st)), 2))
    inten = snd.to_intensity(minimum_pitch=70).values[0]
    if len(inten):
        thr = np.percentile(inten, 90) - 25
        quiet = (inten < thr).astype(int)
        runs, cur = [], 0
        for q in quiet:
            if q:
                cur += 1
            elif cur:
                runs.append(cur)
                cur = 0
        long_pauses = [r for r in runs if r * 0.01 >= 0.5]  # шаг интенсивности ~10 мс
        out["pauses_over_0_5s"] = len(long_pauses)
    return out


TRANSCRIBE_HINT = ("Телефонный звонок ИИ-агента салона/бизнеса в Бишкеке. Речь по-русски или по-кыргызски "
                   "(кыргызская кириллица: ө, ү, ң), часто смешанная. Кыргызский — не казахский.")


def retranscribe(pcm: bytes) -> str:
    """Текст одной реплики заново, с подсказкой кыргызского: разметка пишет кыргызский казахскими буквами."""
    for model in ("gpt-transcribe", "gpt-4o-transcribe"):
        r = requests.post(f"{API}/audio/transcriptions", headers=HDR,
                          data={"model": model, "prompt": TRANSCRIBE_HINT},
                          files={"file": ("rep.wav", wav_bytes(pcm), "audio/wav")}, timeout=120)
        if r.status_code < 400:
            return (r.json().get("text") or "").strip()
    return ""


def parse_json(txt: str) -> dict:
    m = re.search(r"\{.*\}", txt or "", re.S)
    if not m:
        return {"raw": txt}
    try:
        return json.loads(m.group(0))
    except ValueError:
        return {"raw": txt}


def listen_chunk(model: str, pcm: bytes, items: list, lang: str) -> dict:
    lines = "\n".join(f"Реплика {i['n']} ({mmss(i['start'])}): {i['text']}" for i in items)
    hint = {"ky": "Основной язык линии — кыргызский (бишкекский разговорный аралаш с русскими деловыми словами — норма).",
            "ru": "Основной язык линии — русский."}.get(lang, "")
    body = {"model": model, "modalities": ["text"], "messages": [
        {"role": "system", "content": RUBRIC},
        {"role": "user", "content": [
            {"type": "text", "text": f"{hint}\nРеплики агента в этом куске:\n{lines}"},
            {"type": "input_audio", "input_audio": {"data": base64.b64encode(wav_bytes(pcm)).decode(),
                                                    "format": "wav"}}]}]}
    r = requests.post(f"{API}/chat/completions", headers={**HDR, "Content-Type": "application/json"},
                      json=body, timeout=300)
    if r.status_code >= 400:
        return {"error": f"{r.status_code}: {r.text[:300]}"}
    return parse_json(r.json()["choices"][0]["message"].get("content") or "")


def mmss(t: float) -> str:
    return f"{int(t // 60):02d}:{int(t % 60):02d}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("audio")
    ap.add_argument("--agent", help="метка говорящего-агента из разметки (по умолчанию — кто говорит дольше)")
    ap.add_argument("--lang", default="auto", help="ky | ru | auto")
    ap.add_argument("--model", default="gpt-audio")
    ap.add_argument("--out", default=None)
    ap.add_argument("--replies", help="replies.json стенда voice_bench: запись = только агент, без разметки")
    a = ap.parse_args()
    out = a.out or tempfile.mkdtemp(prefix="listen_")
    os.makedirs(out, exist_ok=True)

    pcm = to_wav(a.audio)
    if a.replies:
        segs = [dict(r, speaker="agent") for r in json.load(open(a.replies))["replies"]]
        a.agent = "agent"
    else:
        segs = diarize(a.audio, a.lang)
    if not segs:
        sys.exit("Разметка пустая — нет речи?")
    talk = {}
    for s in segs:
        talk[s["speaker"]] = talk.get(s["speaker"], 0) + s["end"] - s["start"]
    agent = a.agent or max(talk, key=talk.get)
    print("Говорящие (с речи):", {k: round(v, 1) for k, v in talk.items()}, "→ агент:", agent)

    reps = [dict(s, n=i + 1) for i, s in enumerate(x for x in segs if x["speaker"] == agent)]
    print(f"Перерасшифровываю {len(reps)} реплик агента…", flush=True)
    for r in reps:
        piece = cut(pcm, r["start"], r["end"])
        if r["end"] - r["start"] >= 0.5 and not (a.replies and r["text"]):
            r["text"] = retranscribe(piece) or r["text"]
        r["ac"] = acoustics(piece, r["text"])

    gap = b"\x00\x00" * int(0.6 * SR)
    chunks, cur, cur_len = [], [], 0.0
    for r in reps:
        d = r["end"] - r["start"]
        if cur and cur_len + d > CHUNK_SEC:
            chunks.append(cur)
            cur, cur_len = [], 0.0
        cur.append(r)
        cur_len += d + 0.6
    if cur:
        chunks.append(cur)

    heard = {"issues": [], "segments": [], "alive": {"laughs": 0, "backchannels": 0, "emotions": []}, "summary": []}
    for i, ch in enumerate(chunks, 1):
        audio = gap.join(cut(pcm, r["start"], r["end"]) for r in ch)
        print(f"Слушаю кусок {i}/{len(chunks)} ({len(ch)} реплик)…", flush=True)
        res = listen_chunk(a.model, audio, ch, a.lang)
        if res.get("error") or res.get("raw"):
            heard["summary"].append(f"[кусок {i}] {res.get('error') or res.get('raw')[:300]}")
            continue
        heard["issues"] += res.get("issues") or []
        heard["segments"] += res.get("segments") or []
        al = res.get("alive") or {}
        heard["alive"]["laughs"] += int(al.get("laughs") or 0)
        heard["alive"]["backchannels"] += int(al.get("backchannels") or 0)
        if al.get("emotions"):
            heard["alive"]["emotions"].append(al["emotions"])
        if res.get("summary"):
            heard["summary"].append(res["summary"])

    by_n = {r["n"]: r for r in reps}
    sds = [r["ac"]["pitch_sd_st"] for r in reps if "pitch_sd_st" in r["ac"]]
    wps = [r["ac"]["words_per_sec"] for r in reps if r["ac"].get("dur", 0) > 1.5]
    nat = [s.get("naturalness") for s in heard["segments"] if isinstance(s.get("naturalness"), (int, float))]
    md = [f"# Как звучит агент — {os.path.basename(a.audio)}", "",
          f"Реплик агента: {len(reps)}, речь {round(talk[agent], 1)} с из {round(len(pcm) / 2 / SR, 1)} с. "
          f"Модель слуха: {a.model}.", "",
          "## Цифры звука", "",
          f"- Разброс высоты голоса (медиана по репликам): **{statistics.median(sds) if sds else '—'} полутона** "
          f"(живая речь ≈ 2,5–4; меньше 2 — звучит ровно, «по-роботски»)",
          f"- Темп: **{statistics.median(wps) if wps else '—'} слов/с** (разговорная речь ≈ 2–3)",
          f"- Естественность по оценке слуха: **{round(statistics.mean(nat), 1) if nat else '—'} из 5**",
          f"- Смех: {heard['alive']['laughs']}, поддакивания: {heard['alive']['backchannels']}; "
          f"{'; '.join(heard['alive']['emotions'])}", "",
          "## Что режет слух", ""]
    types = {}
    for it in heard["issues"]:
        types[it.get("type", "other")] = types.get(it.get("type", "other"), 0) + 1
    md.append("По типам: " + (", ".join(f"{k} ×{v}" for k, v in sorted(types.items(), key=lambda x: -x[1])) or "нет"))
    md.append("")
    for it in heard["issues"]:
        r = by_n.get(it.get("seg"))
        t = mmss(r["start"]) if r else "?"
        md.append(f"- **{t}** реплика {it.get('seg')} · {it.get('type')} · «{it.get('word')}» — {it.get('note')}"
                  + (f" → {it.get('better')}" if it.get("better") else ""))
    md += ["", "## Итог слуха", ""] + [f"- {s}" for s in heard["summary"]]
    md += ["", "## Реплики агента", ""]
    for r in reps:
        ac = r["ac"]
        md.append(f"{r['n']}. **{mmss(r['start'])}** ({ac.get('dur')} с, {ac.get('words_per_sec')} сл/с, "
                  f"высота ±{ac.get('pitch_sd_st', '—')} пт) {r['text']}")
    with open(os.path.join(out, "report.md"), "w") as f:
        f.write("\n".join(md) + "\n")
    with open(os.path.join(out, "report.json"), "w") as f:
        json.dump({"agent": agent, "talk": talk, "replies": reps, "heard": heard}, f, ensure_ascii=False, indent=1)
    print("\n".join(md[:14]))
    print(f"\nОтчёт: {out}/report.md")


if __name__ == "__main__":
    main()
