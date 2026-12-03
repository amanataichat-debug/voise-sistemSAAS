"""
Память воркера: замер, отчёт в лог, аккуратный перезапуск (03.12.2026).

Сервер на Render (1 ядро, 2 ГБ) дважды за сутки падал «Ran out of memory (used over 2GB)»: память каждого
из 4 воркеров gunicorn росла за день с ~200 МБ, а при превышении Render убивает ВЕСЬ экземпляр — со всеми
звонками сразу. Здесь три вещи:

1. Счётчики «что сейчас идёт в воркере»: голосовые сессии (VoiceSessionCounter — ASGI-обёртка над
   /ws/*, кроме управляющих сокетов шлюзов) и разборы оркестратора (analysis_started/finished).
2. Раз в WORKER_MEMORY_LOG_SECONDS (300) — строка [WORKER-MEM] в лог: память процесса (RSS), пик,
   сессии, разборы, размеры кэшей в памяти. По этим строкам видно, что именно растёт.
3. Перезапуск: память выше WORKER_MAX_RSS_MB (450) → сначала malloc_trim (glibc возвращает системе
   освобождённое); не помогло и в воркере нет ни звонков, ни разборов две проверки подряд → воркер шлёт
   себе SIGTERM. Gunicorn даёт ему доделать запросы и сразу запускает свежий воркер, остальные воркеры
   работают дальше. Только под gunicorn и не раньше WORKER_MIN_UPTIME_SECONDS после старта воркера.
   WORKER_MAX_RSS_MB=0 — выключить перезапуск (замер остаётся).
"""

import asyncio
import ctypes
import os
import signal
import sys
import threading
import time
from typing import Dict, Optional

from backend.core.logging import get_logger

logger = get_logger(__name__)

MAX_RSS_MB = int(os.getenv("WORKER_MAX_RSS_MB", "450") or 0)
CHECK_SECONDS = int(os.getenv("WORKER_MEMORY_CHECK_SECONDS", "60") or 60)
LOG_SECONDS = int(os.getenv("WORKER_MEMORY_LOG_SECONDS", "300") or 300)
MIN_UPTIME_SECONDS = int(os.getenv("WORKER_MIN_UPTIME_SECONDS", "900") or 900)
IDLE_CHECKS_TO_RESTART = 2

# Управляющие сокеты шлюзов живут всё время работы — это не разговор, перезапуску не мешают
# (шлюз сам переподключится к другому воркеру).
_NOT_VOICE_PREFIXES = ("/ws/sip-gateway/control", "/ws/wa-call-gateway/control")

_lock = threading.Lock()
_active: Dict[str, int] = {"voice": 0, "analyses": 0}
_started_at = time.monotonic()
_peak_mb = 0.0


# ───────────────────────────── счётчики ─────────────────────────────

def _add(kind: str, delta: int) -> None:
    with _lock:
        _active[kind] = max(0, _active[kind] + delta)


def analysis_started() -> None:
    _add("analyses", 1)


def analysis_finished() -> None:
    _add("analyses", -1)


def active() -> Dict[str, int]:
    with _lock:
        return dict(_active)


class VoiceSessionCounter:
    """ASGI-обёртка: считает открытые голосовые WebSocket-сессии воркера (/ws/...)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path") or ""
        if scope.get("type") != "websocket" or not path.startswith("/ws/") or path.startswith(_NOT_VOICE_PREFIXES):
            return await self.app(scope, receive, send)
        _add("voice", 1)
        try:
            return await self.app(scope, receive, send)
        finally:
            _add("voice", -1)


# ───────────────────────────── замер ─────────────────────────────

def rss_mb() -> float:
    """Память процесса (RSS) в МБ; 0 — не удалось прочитать."""
    try:
        with open("/proc/self/statm") as f:
            pages = int(f.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE") / (1024 * 1024)
    except Exception:
        try:
            import resource
            return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        except Exception:
            return 0.0


def _malloc_trim() -> bool:
    try:
        return bool(ctypes.CDLL("libc.so.6").malloc_trim(0))
    except Exception:
        return False


def cache_sizes() -> Dict[str, str]:
    """Размеры известных кэшей в памяти воркера (только уже загруженных модулей — ничего не импортирует)."""
    out: Dict[str, str] = {}
    m = sys.modules.get("backend.websockets.handler_eleven")
    if m is not None and hasattr(m, "_GREETING_CACHE"):
        cache = m._GREETING_CACHE
        out["greetings"] = f"{len(cache)} шт/{sum(len(v) for v in list(cache.values())) / 1048576:.1f} МБ"
    m = sys.modules.get("backend.services.salon_media")
    if m is not None and hasattr(m, "_CACHE_SIZE"):
        out["salon_media"] = f"{len(m._CACHE)} шт/{m._CACHE_SIZE / 1048576:.1f} МБ"
    m = sys.modules.get("backend.services.analytics_service")
    if m is not None and hasattr(m, "_CACHE"):
        out["analytics"] = f"{len(m._CACHE)} отчётов"
    return out


def under_gunicorn() -> bool:
    try:
        with open(f"/proc/{os.getppid()}/cmdline", "rb") as f:
            return b"gunicorn" in f.read()
    except Exception:
        return False


def status() -> Dict[str, object]:
    """Для /health: память воркера и что в нём сейчас идёт."""
    return {"rss_mb": round(rss_mb(), 1), "peak_mb": round(_peak_mb, 1), "limit_mb": MAX_RSS_MB, **active()}


# ───────────────────────────── цикл ─────────────────────────────

def _decide(rss: float, busy: Dict[str, int], idle_streak: int, uptime: float) -> tuple:
    """(перезапускать ли, новый счётчик «свободен подряд»). Чистая функция — её проверяет тест."""
    if MAX_RSS_MB <= 0 or rss <= MAX_RSS_MB or uptime < MIN_UPTIME_SECONDS:
        return False, 0
    if busy.get("voice", 0) or busy.get("analyses", 0):
        return False, 0
    idle_streak += 1
    return idle_streak >= IDLE_CHECKS_TO_RESTART, idle_streak


async def monitor_loop() -> None:
    """Фоновый цикл каждого воркера (background_loop): замер, лог, перезапуск при раздутой памяти."""
    global _peak_mb
    gunicorn = under_gunicorn()
    last_log = 0.0
    idle_streak = 0
    over_logged_at = 0.0
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        try:
            rss = rss_mb()
            _peak_mb = max(_peak_mb, rss)
            busy = active()
            now = time.monotonic()
            if MAX_RSS_MB and rss > MAX_RSS_MB:
                _malloc_trim()                       # вернуть системе освобождённое — часто хватает
                rss = rss_mb()
            if now - last_log >= LOG_SECONDS:
                last_log = now
                caches = ", ".join(f"{k} {v}" for k, v in cache_sizes().items()) or "—"
                try:
                    from backend.db.session import pool_status
                    pool = pool_status()
                    pool_txt = f", БД {pool.get('checked_out', '?')}/{pool.get('limit', '?')}"
                except Exception:
                    pool_txt = ""
                logger.info(f"[WORKER-MEM] pid {os.getpid()}: {rss:.0f} МБ (пик {_peak_mb:.0f}, порог "
                            f"{MAX_RSS_MB or 'выкл'}), голосовых сессий {busy['voice']}, разборов "
                            f"{busy['analyses']}{pool_txt}; кэши: {caches}")
            restart, idle_streak = _decide(rss, busy, idle_streak, now - _started_at)
            if MAX_RSS_MB and rss > MAX_RSS_MB and not restart and now - over_logged_at >= 300:
                over_logged_at = now
                logger.warning(f"[WORKER-MEM] pid {os.getpid()}: {rss:.0f} МБ — выше порога {MAX_RSS_MB}; "
                               f"перезапуск, когда не будет звонков и разборов (сейчас {busy['voice']} / "
                               f"{busy['analyses']})")
            if restart and gunicorn:
                logger.warning(f"[WORKER-MEM] pid {os.getpid()}: {rss:.0f} МБ выше порога {MAX_RSS_MB}, звонков "
                               f"и разборов нет — перезапускаю воркер (gunicorn сразу поднимет свежий)")
                os.kill(os.getpid(), signal.SIGTERM)
                return
        except Exception as exc:
            logger.warning(f"[WORKER-MEM] check failed: {exc}")
