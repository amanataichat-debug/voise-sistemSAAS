"""
Отдельный event loop в отдельном потоке для фоновых циклов воркера.

Планировщик задач (каждые 30 с), поллеры личного Telegram (60 с) и Instagram
(90 с), проверки подписок делают синхронные запросы к удалённой БД прямо в
корутинах. В основном event loop воркера, где идут звонки, каждый такой тик
останавливал звук на 0.4–2 с («event loop blocked» в логах звонка): рваный
поток в распознавание, задержки ответа.

Здесь они крутятся в своём loop'е в daemon-потоке: синхронный запрос
блокирует только этот поток (драйвер БД отпускает GIL на сетевом ожидании),
звонки основного loop'а не замечают. Всё, что фоновые циклы порождают через
asyncio.create_task (обработка входящих сообщений оркестратором и т.п.), тоже
живёт в этом loop'е.

Ограничение: фоновый код не должен трогать asyncio-объекты основного loop'а
(вебсокеты звонков, их очереди и события). Сейчас он общается с остальным
приложением только через БД (очередь sip_calls и т.п.).
"""

import asyncio
import threading
from typing import Awaitable, Callable, Dict, List, Optional

from backend.core.logging import get_logger

logger = get_logger(__name__)

MAIN_LANE = "background-jobs"
_loops: Dict[str, asyncio.AbstractEventLoop] = {}
_lock = threading.Lock()

# ───────────────────────────── отдельные потоки («полосы») ─────────────────────────────
# 30.11.2026, владелец: «написал клиенту в WhatsApp — агент молчит 3 минуты, а должен через 15 секунд».
# Все фоновые циклы (напоминания салонов раз в минуту, ИИ-управляющий, «клиент замолчал», воронка, проверки
# подписок, планировщик звонков) и разбор входящих сообщений жили в ОДНОМ потоке. Плановые циклы делают
# синхронные запросы к БД по всем салонам и агентам — пока они шли, таймер «ответить через 15 с» и сам разбор
# оркестратора стояли. Теперь у каждого цикла, кроме переписки, свой поток со своим loop'ом (job_lane): разбор
# сообщений WhatsApp (submit), Telegram (поллер/слушатель) — в MAIN_LANE, его ничто плановое не держит.
# Instagram-поллер тоже в своём потоке (Composio без состояния). Telegram остаётся в MAIN_LANE: слушатель держит
# живое соединение Telethon, и отправки из того же loop'а идут через него.


def _ensure_loop(name: str = MAIN_LANE) -> asyncio.AbstractEventLoop:
    with _lock:
        loop = _loops.get(name)
        if loop is not None:
            return loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()
        ident: List[int] = []

        def run() -> None:
            asyncio.set_event_loop(loop)
            ident.append(threading.get_ident())
            ready.set()
            loop.run_forever()

        threading.Thread(target=run, name=name, daemon=True).start()
        ready.wait()
        _loops[name] = loop
    try:
        from backend.core import loop_watchdog
        loop_watchdog.watch_background(loop, ident[0], name)
    except Exception as e:
        logger.warning(f"[BG-LOOP] watchdog for {name} not started: {e}")
    return loop


def job_lane(factory: Callable[[], Awaitable], lane: str) -> Callable[[], Awaitable]:
    """Пометить фоновый цикл: запускать в своём потоке `lane`, а не в общем потоке переписки."""
    factory._vx_lane = lane
    return factory


def start_background_jobs(jobs: List[Callable[[], Awaitable]]) -> None:
    """Запустить корутины (фабрики без аргументов) в фоновых потоках; падение одной не трогает другие."""

    async def guarded(factory: Callable[[], Awaitable]) -> None:
        name = getattr(factory, "__name__", repr(factory))
        try:
            await factory()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[BG-LOOP] job {name} crashed: {e}", exc_info=True)

    for factory in jobs:
        lane = getattr(factory, "_vx_lane", None) or MAIN_LANE
        asyncio.run_coroutine_threadsafe(guarded(factory), _ensure_loop(lane))
    logger.info(f"[BG-LOOP] {len(jobs)} background job(s) started in {len(_loops)} thread(s)")


def submit(coro) -> None:
    """
    Запустить корутину в фоновом loop'е из любого места — из основного loop'а,
    из asyncio.to_thread или из обычного потока (там своего loop'а нет).
    """
    asyncio.run_coroutine_threadsafe(coro, _ensure_loop())


async def run(coro):
    """
    Выполнить корутину в фоновом loop'е и дождаться результата из текущего loop'а.

    Для работы с синхронными запросами к БД во время живого голоса (голосовой режим оркестратора):
    звук идёт в основном loop'е воркера, а запросы оркестратора к базе блокируют только фоновый поток.
    """
    future = asyncio.run_coroutine_threadsafe(coro, _ensure_loop())
    return await asyncio.wrap_future(future)


# ───────────────────────────── один «главный» воркер для общих циклов ─────────────────────────────
# На Render 4 воркера gunicorn, и раньше КАЖДЫЙ крутил все фоновые циклы: напоминания салонов, ИИ-управляющий,
# отчёты, проверки подписок — ×4 запросов к базе и процессора в те же секунды, когда воркеры отвечают на
# нажатия в кабинете. Дубли сообщений не возникали (idem_key, SKIP LOCKED), но кабинет тормозил.
# Теперь общие циклы идут только в воркере, который держит advisory-блокировку PostgreSQL на своём
# соединении. Воркер упал или потерял соединение — блокировка снимается сама, через ≤20 с её берёт другой.
# Поллеры мессенджеров и планировщик звонков остаются во всех воркерах (у них своя аренда по аккаунту/задаче).
# Выключатель: BG_LEADER=0 — как раньше, во всех воркерах.

import os as _os

LEADER_LOCK_KEY = 29112026
LEADER_CHECK_SECONDS = 20
_leader_conn = None
_leader_flag = False
_leader_task = None
_leader_lock = threading.Lock()


def _leader_try() -> bool:
    """Синхронно: взять или удержать блокировку на своём соединении (вызывается в потоке)."""
    with _leader_lock:          # общие циклы теперь в разных потоках — одно соединение на воркер
        return _leader_try_locked()


def _leader_try_locked() -> bool:
    global _leader_conn, _leader_flag
    try:
        if _leader_conn is not None:
            with _leader_conn.cursor() as cur:
                cur.execute("SELECT 1")
            return _leader_flag
    except Exception:
        try:
            _leader_conn.close()
        except Exception:
            pass
        _leader_conn, _leader_flag = None, False
    try:
        import psycopg2
        from backend.core.config import settings
        url = (settings.DATABASE_URL or "").replace("postgresql+psycopg2://", "postgresql://")
        conn = psycopg2.connect(url, connect_timeout=10, application_name="voksy-bg-leader")
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (LEADER_LOCK_KEY,))
            got = bool(cur.fetchone()[0])
        if got:
            _leader_conn, _leader_flag = conn, True
            logger.info(f"[BG-LOOP] этот воркер (pid {_os.getpid()}) ведёт общие фоновые циклы")
        else:
            conn.close()
        return got
    except Exception as e:
        logger.warning(f"[BG-LOOP] leader check failed: {e}")
        return False


def leader_enabled() -> bool:
    if _os.getenv("BG_LEADER", "1").strip() in ("0", "false", "no"):
        return False
    try:
        from backend.core.config import settings
        return (settings.DATABASE_URL or "").startswith("postgres")
    except Exception:
        return False


def is_leader() -> bool:
    return _leader_flag or not leader_enabled()


async def _leader_watch() -> None:
    global _leader_flag
    while True:
        try:
            await asyncio.to_thread(_leader_try)
        except Exception:
            _leader_flag = False
        await asyncio.sleep(LEADER_CHECK_SECONDS)


def _ensure_leader_watch() -> None:
    """Один наблюдатель главенства на воркер (в первом потоке, который его запросил)."""
    global _leader_task
    with _leader_lock:
        if _leader_task is not None and not _leader_task.done():
            return
        _leader_task = asyncio.ensure_future(_leader_watch())


def leader_only(factory: Callable[[], Awaitable]) -> Callable[[], Awaitable]:
    """Обёртка цикла: работает, только пока этот воркер главный; потерял главенство — цикл останавливается."""
    if not leader_enabled():
        return factory

    async def run() -> None:
        _ensure_leader_watch()
        while True:
            if not _leader_flag:
                await asyncio.to_thread(_leader_try)      # первая попытка сразу, не через 20 с
            if not _leader_flag:
                await asyncio.sleep(LEADER_CHECK_SECONDS)
                continue
            task = asyncio.ensure_future(factory())
            while not task.done():
                await asyncio.sleep(2)
                if not _leader_flag:
                    task.cancel()
                    logger.warning("[BG-LOOP] главенство потеряно — общий цикл остановлен в этом воркере")
                    break
            if task.done() and not task.cancelled():
                task.result()          # цикл кончился/упал — пусть увидит guarded()
                return

    run.__name__ = getattr(factory, "__name__", "job")
    run._vx_lane = getattr(factory, "_vx_lane", None)
    return run
