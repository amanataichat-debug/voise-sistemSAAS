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
from typing import Awaitable, Callable, List, Optional

from backend.core.logging import get_logger

logger = get_logger(__name__)

_loop: Optional[asyncio.AbstractEventLoop] = None
_lock = threading.Lock()


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _lock:
        if _loop is not None:
            return _loop
        loop = asyncio.new_event_loop()
        ready = threading.Event()

        def run() -> None:
            asyncio.set_event_loop(loop)
            ready.set()
            loop.run_forever()

        threading.Thread(target=run, name="background-jobs", daemon=True).start()
        ready.wait()
        _loop = loop
        return loop


def start_background_jobs(jobs: List[Callable[[], Awaitable]]) -> None:
    """Запустить корутины (фабрики без аргументов) в фоновом loop'е; падение одной не трогает другие."""
    loop = _ensure_loop()

    async def guarded(factory: Callable[[], Awaitable]) -> None:
        name = getattr(factory, "__name__", repr(factory))
        try:
            await factory()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error(f"[BG-LOOP] job {name} crashed: {e}", exc_info=True)

    for factory in jobs:
        asyncio.run_coroutine_threadsafe(guarded(factory), loop)
    logger.info(f"[BG-LOOP] {len(jobs)} background job(s) started in a separate thread")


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


def _leader_try() -> bool:
    """Синхронно: взять или удержать блокировку на своём соединении (вызывается в потоке)."""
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
    global _leader_task
    loop = asyncio.get_event_loop()
    if _leader_task is None or _leader_task.done() or getattr(_leader_task, "_vx_loop", None) is not loop:
        _leader_task = asyncio.ensure_future(_leader_watch())
        _leader_task._vx_loop = loop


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
    return run
