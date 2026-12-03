# backend/db/session.py

import os
from typing import Generator, Optional

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.pool import NullPool

from backend.core.config import settings
from backend.core.logging import get_logger

logger = get_logger(__name__)

# Build the database URL
DATABASE_URL = os.getenv("DATABASE_URL", settings.DATABASE_URL)
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL environment variable is not set")

# Пул соединений (22.11.2026). Было NullPool: каждая сессия заново открывала SSL-соединение с Postgres,
# на Render это 1–2,5 с. Синхронные запросы кабинета (авторизация, опрос инбокса) шли в том же цикле событий,
# что и звук звонка, и каждый такой запрос замораживал звонок на секунды (журнал звонка a72651fc: «Сервер
# замер на 2.4 с … psycopg2 connect»): модель слышала клиента поздно и пачкой — «не слушает», «кабельский»
# вместо «кыргызский». Пул держит соединения открытыми, запрос занимает миллисекунды. DB_POOL=0 — прежний NullPool.
DB_POOL = (os.getenv("DB_POOL", "1").strip().lower() not in ("0", "false", "no", "off")
           and DATABASE_URL.startswith(("postgres", "postgresql")))
DB_POOL_SIZE = int(os.getenv("DB_POOL_SIZE", "3") or 3)          # держим открытыми на воркер
# Сверх пула под пик (03.12.2026: 17 → 7, итого ≤ 10 на воркер). У базы max_connections 103; 4 воркера, а во
# время деплоя Render старый и новый экземпляры работают вместе — 2 × 4 × 10 = 80 + LISTEN журнала записи.
# С 20 на воркер пик деплоя упирался в лимит базы («too many connections» у всех сразу). Соединение больше
# не держится на весь звонок/поток (release_connection ниже), поэтому 10 на воркер хватает с запасом.
DB_MAX_OVERFLOW = int(os.getenv("DB_MAX_OVERFLOW", "7") or 7)

# Предохранители на стороне базы (03.12.2026). Без них зависший запрос или забытая транзакция держали
# соединение бесконечно. Пороги щедрые — бьют только по настоящим зависаниям, а не по долгим, но живым
# операциям (миграции при старте, годовой отчёт ≈1 с). 0 — выключить.
#  statement_timeout — один запрос дольше 2 минут обрывается;
#  idle_in_transaction_session_timeout — транзакция, открытая и брошенная дольше 30 минут (дольше самого
#  длинного звонка, SIP_MAX_CALL_SECONDS=1500), закрывается базой вместе с соединением.
DB_STATEMENT_TIMEOUT_MS = int(os.getenv("DB_STATEMENT_TIMEOUT_MS", "120000") or 0)
DB_IDLE_TX_TIMEOUT_MS = int(os.getenv("DB_IDLE_TX_TIMEOUT_MS", "1800000") or 0)

try:
    _connect_args = {"sslmode": "require"}       # Adjust sslmode as needed (e.g. 'disable' in dev)
    _pg_options = " ".join(
        f"-c {name}={value}" for name, value in (
            ("statement_timeout", DB_STATEMENT_TIMEOUT_MS),
            ("idle_in_transaction_session_timeout", DB_IDLE_TX_TIMEOUT_MS),
        ) if value > 0
    )
    if _pg_options and DATABASE_URL.startswith(("postgres", "postgresql")):
        _connect_args["options"] = _pg_options
    pool_kwargs = (
        dict(pool_size=DB_POOL_SIZE, max_overflow=DB_MAX_OVERFLOW, pool_recycle=300, pool_timeout=30)
        if DB_POOL else dict(poolclass=NullPool)
    )
    engine = create_engine(
        DATABASE_URL,
        echo=settings.DEBUG,
        pool_pre_ping=True,                          # Detect and refresh stale DB connections
        connect_args=_connect_args,
        **pool_kwargs,
    )
    # Воркер gunicorn после fork не должен делить соединения родителя (preload_app): дочерний процесс
    # забывает унаследованный пул, не закрывая чужие сокеты (рекомендация SQLAlchemy).
    if DB_POOL and hasattr(os, "register_at_fork"):
        os.register_at_fork(after_in_child=lambda: engine.dispose(close=False))

    # Mask sensitive parts for logging
    database_url_masked = DATABASE_URL.split("@")[-1] if "@" in DATABASE_URL else "database"
    logger.info(f"Database engine created for {database_url_masked} "
                f"(pool={'on ' + str(DB_POOL_SIZE) + '+' + str(DB_MAX_OVERFLOW) if DB_POOL else 'off'})")

except Exception as e:
    logger.error(f"Failed to create database engine: {e}")
    raise

# ── Занятость пула (для /health и журнала) ──────────────────────────────────────────────────────────────
# Пул воркера выбран целиком → следующие запросы ждут pool_timeout (30 с) и падают 500. Отмечаем, с какого
# момента пул полон, и раз в минуту пишем предупреждение, пока занято ≥ 80 %.
import time as _time
from sqlalchemy import event as _pool_event

POOL_LIMIT = DB_POOL_SIZE + DB_MAX_OVERFLOW if DB_POOL else 0
_POOL_STATE = {"full_since": None, "peak": 0, "warned_at": 0.0}


def _pool_checked_out() -> int:
    try:
        return int(engine.pool.checkedout())
    except Exception:
        return 0


if DB_POOL:
    @_pool_event.listens_for(engine, "checkout")
    def _on_checkout(dbapi_conn, record, proxy):
        used = _pool_checked_out()
        _POOL_STATE["peak"] = max(_POOL_STATE["peak"], used)
        if used >= POOL_LIMIT and _POOL_STATE["full_since"] is None:
            _POOL_STATE["full_since"] = _time.monotonic()
        if used * 5 >= POOL_LIMIT * 4:
            now = _time.monotonic()
            if now - _POOL_STATE["warned_at"] >= 60:
                _POOL_STATE["warned_at"] = now
                logger.warning(f"[DB-POOL] занято {used} из {POOL_LIMIT} соединений воркера (pid {os.getpid()})")

    @_pool_event.listens_for(engine, "checkin")
    def _on_checkin(dbapi_conn, record):
        _POOL_STATE["full_since"] = None   # соединение вернулось — пул уже не полон


# Configure a session factory
SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine
)

# Записи, отправленные в базу (flush), но ещё не закоммиченные: release_connection их не коммитит — иначе
# изменилось бы поведение кода (раньше откат в конце отменял бы их). Отслеживаем событиями сессии.
from sqlalchemy import event as _sa_event


@_sa_event.listens_for(SessionLocal, "after_flush")
def _mark_flushed(session, flush_context):
    session.info["_voksy_unflushed_commit"] = True


@_sa_event.listens_for(SessionLocal, "after_commit")
@_sa_event.listens_for(SessionLocal, "after_rollback")
def _clear_flushed(session):
    session.info.pop("_voksy_unflushed_commit", None)


def get_db() -> Generator[Session, None, None]:
    """
    FastAPI dependency that yields a database session and ensures it's closed.
    """
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def release_connection(db: Optional[Session], where: str = "") -> bool:
    """
    Вернуть соединение сессии в пул, не трогая загруженные объекты (03.12.2026).

    Сессия занимает соединение пула с первого запроса до commit/rollback/close. Голосовые сокеты получают
    сессию на старте звонка, читают ассистента, агента, знания — и дальше 5–25 минут не коммитят: соединение
    висело «idle in transaction» весь звонок, и десяток звонков + открытые журналы записи выбирали весь пул
    воркера (остальные запросы ждали 30 с и падали 500). Вызывается перед долгой фазой (разговор, поток):
    завершает читающую транзакцию; объекты остаются загруженными (на этот commit expire_on_commit=False), подмены
    в памяти (set_committed_value) не теряются, а прежняя настройка сессии восстанавливается. Следующий запрос через эту же сессию возьмёт соединение заново.

    Чужие изменения не коммитим: если в сессии есть new/dirty/deleted или записи, уже отправленные flush'ем,
    но не закоммиченные, — ничего не делаем (соединение остаётся занятым, как раньше). Так завершается только
    ЧИТАЮЩАЯ транзакция и логика кода не меняется: что откатилось бы раньше — откатится и теперь.
    """
    if db is None:
        return False
    try:
        if not db.in_transaction():
            return True
        if db.new or db.dirty or db.deleted or db.info.get("_voksy_unflushed_commit"):
            logger.warning(f"[DB] {where or 'release_connection'}: в сессии есть несохранённые изменения — "
                           f"соединение не отпущено")
            return False
        prev = db.expire_on_commit
        db.expire_on_commit = False      # объекты не перечитываются из базы после этого commit
        try:
            db.commit()
        finally:
            db.expire_on_commit = prev   # дальше сессия ведёт себя как раньше
        return True
    except Exception as exc:
        logger.warning(f"[DB] {where or 'release_connection'}: не удалось отпустить соединение: {exc}")
        try:
            db.rollback()
        except Exception:
            pass
        return False


def pool_status() -> dict:
    """Занятость пула этого воркера (для /health): сколько занято, предел, пик, сколько секунд пул полон."""
    if not DB_POOL:
        return {"pooled": False}
    full_since = _POOL_STATE["full_since"]
    return {
        "pid": os.getpid(),
        "checked_out": _pool_checked_out(),
        "limit": POOL_LIMIT,
        "peak": _POOL_STATE["peak"],
        "full_for_s": round(_time.monotonic() - full_since, 1) if full_since is not None else 0,
    }
