"""
Память воркера и соединения БД (ветка 0312-2026, 03.12.2026).

Сервер на Render (1 ядро, 2 ГБ) падал «Ran out of memory», а соединения пула держались весь звонок.
Проверяем без сети и БД: решение о перезапуске (только без звонков и разборов), счётчик голосовых сессий,
пределы кэшей, освобождение соединения перед долгой фазой расставлено во всех голосовых хендлерах.
Запуск: python scripts/voice_tests/test_worker_memory.py
"""
import asyncio
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.update(HOST_URL="http://x", DATABASE_URL="sqlite://", PRODUCTION="false")
import backend.core.config  # noqa: E402,F401
from backend.core import worker_memory as wm  # noqa: E402

failures = 0


def check(name, ok, extra=""):
    global failures
    print(("PASS " if ok else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    if not ok:
        failures += 1


# ── решение о перезапуске ──
LIM, UP = wm.MAX_RSS_MB, wm.MIN_UPTIME_SECONDS + 1
idle = {"voice": 0, "analyses": 0}
check("порог по умолчанию 450 МБ", LIM == 450, LIM)
check("ниже порога — не перезапускаем", wm._decide(LIM - 1, idle, 5, UP) == (False, 0))
check("выше порога, но идёт звонок — ждём", wm._decide(LIM + 50, {"voice": 1, "analyses": 0}, 1, UP) == (False, 0))
check("выше порога, идёт разбор — ждём", wm._decide(LIM + 50, {"voice": 0, "analyses": 2}, 1, UP) == (False, 0))
check("свеж после старта — не перезапускаем", wm._decide(LIM + 50, idle, 1, 10) == (False, 0))
check("первая свободная проверка — ещё рано", wm._decide(LIM + 50, idle, 0, UP) == (False, 1))
check("вторая свободная проверка подряд — перезапуск", wm._decide(LIM + 50, idle, 1, UP) == (True, 2))


# ── счётчик голосовых сессий ──
async def _ws_counter():
    seen = {}

    async def inner(scope, receive, send):
        seen[scope["path"]] = wm.active()["voice"]

    app = wm.VoiceSessionCounter(inner)
    for path, typ in (("/ws/sip/1", "websocket"), ("/ws/sip-gateway/control", "websocket"),
                      ("/ws/wa-call-gateway/control", "websocket"), ("/api/x", "http"), ("/ws/eleven/2", "websocket")):
        await app({"type": typ, "path": path}, None, None)
    return seen

seen = asyncio.run(_ws_counter())
check("звонок /ws/sip/... считается", seen["/ws/sip/1"] == 1)
check("виджет /ws/eleven/... считается", seen["/ws/eleven/2"] == 1)
check("управляющие сокеты шлюзов не считаются",
      seen["/ws/sip-gateway/control"] == 0 and seen["/ws/wa-call-gateway/control"] == 0)
check("HTTP не считается", seen["/api/x"] == 0)
check("после закрытия счётчик вернулся к нулю", wm.active()["voice"] == 0)
wm.analysis_started(); wm.analysis_started(); wm.analysis_finished()
check("счётчик разборов", wm.active()["analyses"] == 1)
wm.analysis_finished(); wm.analysis_finished()
check("счётчик разборов не уходит в минус", wm.active()["analyses"] == 0)
check("память процесса читается", wm.rss_mb() > 10, wm.rss_mb())

# ── пределы кэшей ──
src = lambda p: open(os.path.join(ROOT, p), encoding="utf-8").read()
check("приветствий в кэше по умолчанию 20", '"ELEVEN_GREETING_CACHE_MAX", "20"' in src("backend/websockets/handler_eleven.py"))
check("фото салонов в кэше по умолчанию 16 МБ", '"SALON_MEDIA_CACHE_MB", "16"' in src("backend/services/salon_media.py"))
from backend.services import analytics_service as an  # noqa: E402
an._CACHE.clear()
calls = []
an.build_report = lambda db, user, **kw: calls.append(kw) or {"n": len(calls)}


class _U:
    def __init__(self, i):
        self.id = i


an.CACHE_TTL = 0.0  # всё сразу протухает
for i in range(5):
    an.cached_report(None, _U(i), period="7d")
check("протухшие отчёты выбрасываются сразу", len(an._CACHE) == 1, len(an._CACHE))
an.CACHE_TTL = 3600.0
for i in range(an.CACHE_MAX_ITEMS + 30):
    an.cached_report(None, _U(f"u{i}"), period="7d")
check(f"живых отчётов не больше {an.CACHE_MAX_ITEMS}", len(an._CACHE) <= an.CACHE_MAX_ITEMS, len(an._CACHE))
before = len(calls)
an.cached_report(None, _U(f"u{an.CACHE_MAX_ITEMS + 29}"), period="7d")
check("свежий отчёт берётся из кэша", len(calls) == before)

# ── соединение БД отпускается перед долгой фазой ──
for path, marker in (("backend/api/sip_gateway.py", 'release_connection(db, f"sip call'),
                     ("backend/websockets/handler_eleven.py", 'release_connection(db, f"eleven {client_id}")'),
                     ("backend/websockets/handler_eleven.py", 'release_connection(db, f"eleven gpt-live'),
                     ("backend/websockets/handler_gemini_live.py", 'release_connection(db, f"gemini-live'),
                     ("backend/websockets/handler_live.py", 'release_connection(db, f"live'),
                     ("backend/websockets/handler_fish.py", 'release_connection(db, f"fish'),
                     ("backend/websockets/handler_gemini.py", 'release_connection(db, f"gemini {client_id}")'),
                     ("backend/websockets/handler_owner_voice.py", 'release_connection(db, f"owner voice'),
                     ("backend/api/booking.py", "db.close()\n    return StreamingResponse(stream.events(user_id"),
                     ("backend/services/agent_orchestrator.py", 'release_connection(db, "postcall queue")')):
    check(f"{path}: {marker[:40]}", marker in src(path))
orch = src("backend/services/agent_orchestrator.py")
check("оркестратор: соединение отпускается перед каждым вызовом модели",
      orch.count('release_connection(db, "orchestrator llm")') >= 7)
check("второй движок models.base без пула", "poolclass=NullPool" in src("backend/models/base.py"))
check("app: счётчик сессий и цикл памяти подключены",
      "add_middleware(VoiceSessionCounter)" in src("app.py") and "worker_memory_loop," in src("app.py"))

print("\nПРОВАЛОВ:", failures)
sys.exit(1 if failures else 0)
