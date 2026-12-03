"""
Instagram: авто-принятие «Запросов на переписку» (ветка 0312-2026, 03.12.2026).

Проблема. Бот получает Instagram Direct через Composio (core/instagram_poller.py), а Composio видит
только «Основные» / «Общие». Новый клиент (не подписан на аккаунт, пишет впервые, пришёл из
рекламы) попадает в «Запросы» или «Скрытые запросы» — бот его не видит и молчит. Если перенести
диалог в «Общие» руками, бот отвечает (проверил владелец 03.12.2026).

Решение (неофициальное, согласовано с владельцем): вход в Instagram владельца библиотекой instagrapi —
так, как входит приложение Instagram на телефоне. Раз в минуту (IG_REQUESTS_INTERVAL) смотрим
«Запросы» (direct_v2/pending_inbox), раз в две минуты (IG_REQUESTS_HIDDEN_INTERVAL) — «Скрытые
запросы» (direct_v2/spam_inbox) и принимаем ЛИЧНЫЕ диалоги (группы не трогаем). Принятый диалог
переезжает в «Основные» — его видит Composio, поллер сразу переопрашивается (schedule_due), и бот
отвечает тем же путём, что всем (новый тред: хвост сообщений клиента без ответа ≤ 23 ч).

Пароль НЕ хранится: им пользуется только поток входа, в базе — зашифрованные настройки клиента
instagrapi (cookies, «устройство»). Ключ шифрования — IG_SESSION_KEY (ключ Fernet) или, если не
задан, выводится из JWT_SECRET_KEY.

Вход идёт в отдельном потоке того воркера, что принял «Включить». Код подтверждения (2FA или
«Это вы?» по почте/SMS) владелец вводит в кабинете: API кладёт его в pending_code, поток забирает
из базы (любой воркер). Проверка «Запросов» — только в главном воркере (leader_only).

Риски (владелец предупреждён в окне подключения): это неофициальный вход, Instagram может попросить
подтвердить вход, завершить сессию или временно ограничить действия; с серверного IP (Render,
Франкфурт) вход чаще вызывает проверку — можно задать IG_REQUESTS_PROXY (резидентный прокси).

Выключатель: IG_REQUESTS_ENABLED=0.
"""

import asyncio
import base64
import hashlib
import os
import random
import re
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from backend.core.config import settings
from backend.core.logging import get_logger
from backend.models.ig_requests import AgentIgRequestsAccount, IgRequestsStatus as St

logger = get_logger(__name__)

INTERVAL_SECONDS = max(30, int(os.getenv("IG_REQUESTS_INTERVAL", "60") or 60))
HIDDEN_INTERVAL_SECONDS = max(60, int(os.getenv("IG_REQUESTS_HIDDEN_INTERVAL", "120") or 120))
MAX_APPROVE_PER_CHECK = 15
DAILY_APPROVE_MAX = max(10, int(os.getenv("IG_REQUESTS_DAILY_MAX", "300") or 300))
CODE_WAIT_SECONDS = 300          # сколько поток входа ждёт код от владельца
CODE_POLL_SECONDS = 2.0          # как часто поток входа смотрит, ввёл ли владелец код
LOGIN_STALE_SECONDS = 420        # вход «завис» (воркер перезапустили) — показываем ошибку
LOOP_STEP_SECONDS = 10
MAX_BACKOFF_SECONDS = 1800
KEEP_LAST_APPROVED = 10

# Тесты подменяют фабрику клиента (без сети и без instagrapi)
CLIENT_FACTORY: Optional[Callable[[], Any]] = None

_INBOX_PARAMS = {"visual_message_return_type": "unseen", "persistentBadging": "true", "is_prefetching": "false"}
_LAST_HIDDEN: Dict[str, float] = {}
_LOGIN_THREADS: Dict[str, threading.Thread] = {}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ============================================================================
# ДОСТУПНОСТЬ И ШИФРОВАНИЕ
# ============================================================================

def enabled() -> bool:
    return (os.getenv("IG_REQUESTS_ENABLED", "1") or "1").strip().lower() not in ("0", "false", "no", "off")


def library_ok() -> bool:
    if CLIENT_FACTORY is not None:
        return True
    try:
        import instagrapi  # noqa: F401
        return True
    except Exception:
        return False


def available() -> bool:
    return enabled() and library_ok()


def unavailable_reason() -> str:
    if not enabled():
        return "Авто-принятие запросов выключено на сервере"
    if not library_ok():
        return "На сервере не установлена библиотека Instagram — напишите в поддержку"
    return ""


def _fernet():
    from cryptography.fernet import Fernet
    key = (os.getenv("IG_SESSION_KEY") or "").strip()
    if key:
        try:
            return Fernet(key.encode())
        except Exception:
            logger.warning("[IG-REQ] IG_SESSION_KEY не ключ Fernet — ключ выводится из него")
            seed = key
    else:
        seed = settings.JWT_SECRET_KEY or ""
    raw = hashlib.sha256(("voksy-ig-session:" + seed).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(raw))


def encrypt_settings(data: Dict[str, Any]) -> str:
    import json
    return _fernet().encrypt(json.dumps(data, default=str).encode()).decode()


def decrypt_settings(token: str) -> Dict[str, Any]:
    import json
    return json.loads(_fernet().decrypt((token or "").encode()).decode())


# ============================================================================
# КЛИЕНТ INSTAGRAPI
# ============================================================================

def make_client():
    if CLIENT_FACTORY is not None:
        return CLIENT_FACTORY()
    from instagrapi import Client
    cl = Client()
    cl.delay_range = [1, 3]   # паузы между запросами, как у человека
    for fn, args, kwargs in (
        ("set_locale", ("ru_RU",), {}),
        ("set_country", ("KG",), {}),
        ("set_country_code", (996,), {}),
        ("set_timezone_offset", (6 * 3600,), {"timezone_name": "Asia/Bishkek"}),
    ):
        try:
            getattr(cl, fn)(*args, **kwargs)
        except Exception:
            pass
    # По умолчанию instagrapi спрашивает код через input() — в фоне сервера это не годится:
    # проверка «Запросов» на просьбу подтвердить вход сразу получает ChallengeRequired (→ «войти заново»),
    # а поток входа ставит свои обработчики (_login_worker).
    cl.challenge_code_handler = lambda *_a, **_k: ""

    def _no_password_change(*_a, **_k):
        raise PasswordChangeRequired()
    cl.change_password_handler = _no_password_change
    proxy = (os.getenv("IG_REQUESTS_PROXY") or "").strip()
    if proxy:
        try:
            cl.set_proxy(proxy)
        except Exception as e:
            logger.warning(f"[IG-REQ] proxy not set: {e}")
    return cl


def clean_username(value: str) -> str:
    v = (value or "").strip()
    m = re.search(r"instagram\.com/([A-Za-z0-9._]+)", v)
    if m:
        v = m.group(1)
    v = v.lstrip("@").strip().lower()
    return v if re.fullmatch(r"[a-z0-9._]{1,30}", v) else ""


def _exc_names(e: BaseException) -> set:
    return {c.__name__ for c in type(e).__mro__}


class CodeTimeout(Exception):
    pass


class LoginCancelled(Exception):
    pass


class PasswordChangeRequired(Exception):
    pass


def human_error(e: BaseException) -> str:
    """Ошибка instagrapi → понятный владельцу текст (по имени класса: тестам не нужна библиотека)."""
    names = _exc_names(e)
    if names & {"BadPassword", "BadCredentials"}:
        return "Неверный логин или пароль Instagram. Проверьте и попробуйте снова."
    if "CodeTimeout" in names:
        return "Код подтверждения не ввели за 5 минут. Нажмите «Включить» и начните заново."
    if "PasswordChangeRequired" in names or "LegacyForceSetNewPasswordForm" in names or "ResetPasswordError" in names:
        return "Instagram просит сменить пароль. Смените его в приложении Instagram и подключите снова."
    if names & {"ProxyAddressIsBlocked", "SentryBlock"}:
        return ("Instagram не пускает вход с адреса нашего сервера. Подтвердите вход в приложении Instagram "
                "(«Это я») и попробуйте ещё раз; если не помогло — напишите в поддержку.")
    if names & {"ChallengeRequired", "ChallengeError", "ChallengeUnknownStep", "ChallengeRedirection",
                "ChallengeSelfieCaptcha", "RecaptchaChallengeForm", "CaptchaChallengeRequired"}:
        return ("Instagram попросил подтвердить вход. Откройте приложение Instagram на телефоне, нажмите "
                "«Это я» в уведомлении о входе, затем снова нажмите «Включить» здесь.")
    if names & {"PleaseWaitFewMinutes", "RateLimitError"}:
        return "Instagram просит подождать несколько минут. Попробуйте позже."
    if "FeedbackRequired" in names:
        return "Instagram временно ограничил действия аккаунта. Попробуем позже сами."
    if "InvalidToken" in names:
        return "Сохранённый вход больше не открывается (на сервере сменили ключ). Нажмите «Войти заново»."
    if names & {"LoginRequired", "ClientLoginRequired"}:
        return "Instagram завершил вход. Нажмите «Войти заново»."
    if "TwoFactorRequired" in names:
        return "Код подтверждения не подошёл. Нажмите «Включить» и попробуйте ещё раз."
    text = str(e).strip().splitlines()[0][:200] if str(e).strip() else type(e).__name__
    return f"Не удалось: {text}"


_SESSION_LOST = {"LoginRequired", "ClientLoginRequired", "ChallengeRequired", "ChallengeError",
                 "ChallengeUnknownStep", "ChallengeRedirection", "ChallengeSelfieCaptcha",
                 "RecaptchaChallengeForm", "CaptchaChallengeRequired", "BadPassword",
                 "LegacyForceSetNewPasswordForm", "ResetPasswordError",
                 "InvalidToken"}   # сменили ключ шифрования (JWT_SECRET_KEY / IG_SESSION_KEY) — нужен новый вход
_SLOW_DOWN = {"PleaseWaitFewMinutes", "RateLimitError", "FeedbackRequired", "ProxyAddressIsBlocked", "SentryBlock"}


# ============================================================================
# СТРОКА АККАУНТА
# ============================================================================

def get_account(db, agent_id) -> Optional[AgentIgRequestsAccount]:
    return db.query(AgentIgRequestsAccount).filter(AgentIgRequestsAccount.agent_config_id == agent_id).first()


def get_or_create(db, agent) -> AgentIgRequestsAccount:
    acc = get_account(db, agent.id)
    if acc is None:
        acc = AgentIgRequestsAccount(user_id=agent.user_id, agent_config_id=agent.id, status=St.OFF,
                                     accept_requests=True, accept_hidden=True, approved_total=0, fail_count=0)
        db.add(acc)
        db.flush()
    return acc


def expire_stale_login(db, acc) -> bool:
    """Вход идёт дольше LOGIN_STALE_SECONDS — воркер с потоком входа перезапустили (деплой)."""
    if acc is None or acc.status not in (St.LOGGING_IN, St.NEED_CODE):
        return False
    started = _aware(acc.login_started_at)
    if started and (_now() - started).total_seconds() > LOGIN_STALE_SECONDS:
        acc.status = St.ERROR
        acc.attempt = None
        acc.pending_code = None
        acc.last_error = "Вход прервался (сервер перезапускался). Нажмите «Включить» ещё раз."
        db.commit()
        return True
    return False


def state(db, agent) -> Dict[str, Any]:
    from backend.models.agent_connector import AgentConnector
    acc = get_account(db, agent.id)
    if acc is not None:
        expire_stale_login(db, acc)
    ig = db.query(AgentConnector).filter(
        AgentConnector.agent_config_id == agent.id,
        AgentConnector.toolkit == "instagram",
    ).first()
    out: Dict[str, Any] = {
        "available": available(),
        "reason": unavailable_reason(),
        "instagram_connected": bool(ig and ig.status == "connected"),
        "interval_seconds": INTERVAL_SECONDS,
        "status": acc.status if acc else St.OFF,
        "username": acc.username if acc else None,
        "accept_requests": bool(acc.accept_requests) if acc else True,
        "accept_hidden": bool(acc.accept_hidden) if acc else True,
        "code_kind": acc.code_kind if acc and acc.status == St.NEED_CODE else None,
        "code_hint": acc.code_hint if acc and acc.status == St.NEED_CODE else None,
        "last_check_at": _iso(acc.last_check_at) if acc else None,
        "last_ok_at": _iso(acc.last_ok_at) if acc else None,
        "last_error": acc.last_error if acc else None,
        "approved_total": int(acc.approved_total or 0) if acc else 0,
        "last_approved_at": _iso(acc.last_approved_at) if acc else None,
        "last_approved": list(acc.last_approved or [])[:KEEP_LAST_APPROVED] if acc else [],
    }
    return out


def _iso(dt) -> Optional[str]:
    dt = _aware(dt)
    return dt.isoformat() if dt else None


# ============================================================================
# ВХОД (отдельный поток)
# ============================================================================

def _session():
    from backend.db.session import SessionLocal
    return SessionLocal()


def _by_id(db, acc_id) -> Optional[AgentIgRequestsAccount]:
    key = acc_id if isinstance(acc_id, uuid.UUID) else uuid.UUID(str(acc_id))
    return db.query(AgentIgRequestsAccount).filter(AgentIgRequestsAccount.id == key).first()


def start_login(db, agent, username: str, password: str) -> AgentIgRequestsAccount:
    acc = get_or_create(db, agent)
    token = uuid.uuid4().hex[:16]
    acc.username = username
    acc.status = St.LOGGING_IN
    acc.attempt = token
    acc.login_started_at = _now()
    acc.pending_code = None
    acc.code_kind = None
    acc.code_hint = None
    acc.last_error = None
    acc.fail_count = 0
    db.commit()
    th = threading.Thread(target=_login_worker, args=(str(acc.id), token, username, password),
                          name=f"ig-login-{str(acc.id)[:8]}", daemon=True)
    _LOGIN_THREADS[str(acc.id)] = th
    th.start()
    return acc


def submit_code(db, acc, code: str) -> bool:
    if acc is None or acc.status != St.NEED_CODE:
        return False
    acc.pending_code = code
    db.commit()
    return True


def _choice_kind(choice) -> str:
    v = str(getattr(choice, "value", choice) or "").lower()
    if "1" == v or "email" in v:
        return "email"
    if "0" == v or "sms" in v or "phone" in v:
        return "sms"
    return "email"


_CODE_HINTS = {
    "2fa": "Instagram прислал код (SMS или приложение-аутентификатор, как вы обычно входите). Введите его здесь.",
    "2fa_retry": "Код не подошёл. Проверьте и введите новый код.",
    "email": "Instagram отправил код подтверждения входа на вашу почту. Введите его здесь.",
    "sms": "Instagram отправил код подтверждения входа по SMS. Введите его здесь.",
}


def _wait_code(acc_id: str, attempt: str, kind: str, hint_key: Optional[str] = None,
               timeout: Optional[float] = None, poll: Optional[float] = None) -> str:
    """Ждём код от владельца (кладёт API в pending_code). Отмена (новая попытка / отключение) → LoginCancelled."""
    timeout = timeout or CODE_WAIT_SECONDS
    poll = poll or CODE_POLL_SECONDS
    db = _session()
    try:
        acc = _by_id(db, acc_id)
        if acc is None or acc.attempt != attempt:
            raise LoginCancelled()
        acc.status = St.NEED_CODE
        acc.code_kind = kind
        acc.code_hint = _CODE_HINTS.get(hint_key or kind, _CODE_HINTS["2fa"])
        acc.pending_code = None
        acc.login_started_at = _now()   # продлеваем «свежесть» входа, пока ждём код
        db.commit()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            time.sleep(poll)
            db.expire_all()
            acc = _by_id(db, acc_id)
            if acc is None or acc.attempt != attempt:
                raise LoginCancelled()
            code = (acc.pending_code or "").strip()
            if code:
                acc.pending_code = None
                acc.status = St.LOGGING_IN
                acc.login_started_at = _now()
                db.commit()
                return code
        raise CodeTimeout()
    finally:
        db.close()


def _login_worker(acc_id: str, attempt: str, username: str, password: str) -> None:
    try:
        cl = make_client()
        cl.challenge_code_handler = lambda _u, choice=None: _wait_code(acc_id, attempt, _choice_kind(choice))

        def _no_password_change(_u):
            raise PasswordChangeRequired()
        cl.change_password_handler = _no_password_change

        try:
            cl.login(username, password)
        except Exception as e:
            if "TwoFactorRequired" not in _exc_names(e):
                raise
            hint = "2fa"
            for _ in range(3):
                code = _wait_code(acc_id, attempt, "2fa", hint)
                try:
                    cl.login(username, password, verification_code=code)
                    break
                except Exception as e2:
                    if "TwoFactorRequired" not in _exc_names(e2) and not (_exc_names(e2) & {"ClientError"}
                                                                         and "code" in str(e2).lower()):
                        raise
                    hint = "2fa_retry"
            else:
                raise e
        _finish_login(acc_id, attempt, cl)
    except LoginCancelled:
        logger.info(f"[IG-REQ] login {acc_id[:8]} cancelled")
    except Exception as e:
        logger.warning(f"[IG-REQ] login {acc_id[:8]} failed: {type(e).__name__}: {str(e)[:200]}")
        _fail_login(acc_id, attempt, human_error(e))
    finally:
        _LOGIN_THREADS.pop(acc_id, None)


def _finish_login(acc_id: str, attempt: str, cl) -> None:
    db = _session()
    try:
        acc = _by_id(db, acc_id)
        if acc is None or acc.attempt != attempt:
            return
        acc.session_enc = encrypt_settings(cl.get_settings())
        acc.ig_user_id = str(getattr(cl, "user_id", "") or "") or None
        acc.status = St.ACTIVE
        acc.code_kind = None
        acc.code_hint = None
        acc.pending_code = None
        acc.last_error = None
        acc.fail_count = 0
        acc.next_check_at = _now()
        db.commit()
        logger.info(f"[IG-REQ] login {acc_id[:8]} ok (@{acc.username})")
    finally:
        db.close()


def _fail_login(acc_id: str, attempt: str, message: str) -> None:
    db = _session()
    try:
        acc = _by_id(db, acc_id)
        if acc is None or acc.attempt != attempt:
            return
        acc.status = St.ERROR
        acc.code_kind = None
        acc.code_hint = None
        acc.pending_code = None
        acc.last_error = message
        db.commit()
    except Exception:
        db.rollback()
    finally:
        db.close()


def disconnect(db, acc) -> None:
    if acc is None:
        return
    acc.status = St.OFF
    acc.session_enc = None
    acc.attempt = None
    acc.pending_code = None
    acc.code_kind = None
    acc.code_hint = None
    acc.last_error = None
    acc.next_check_at = None
    db.commit()


# ============================================================================
# ПРОВЕРКА «ЗАПРОСОВ»
# ============================================================================

def _threads(cl, endpoint: str) -> List[Dict[str, Any]]:
    res = cl.private_request(endpoint, params=dict(_INBOX_PARAMS)) or {}
    inbox = res.get("inbox") or {}
    return [t for t in (inbox.get("threads") or []) if isinstance(t, dict)]


def _personal(thread: Dict[str, Any]) -> bool:
    if thread.get("is_group"):
        return False
    users = thread.get("users") or []
    return len(users) <= 1


def _peer(thread: Dict[str, Any]) -> str:
    users = thread.get("users") or []
    if users and isinstance(users[0], dict):
        return str(users[0].get("username") or "")
    return str(thread.get("thread_title") or "")


_DAY_COUNT: Dict[str, Tuple[str, int]] = {}   # принято за сутки (UTC) — в памяти главного воркера


def _approved_today(key: str, now: datetime) -> int:
    day, n = _DAY_COUNT.get(key, ("", 0))
    return n if day == now.date().isoformat() else 0


def _count_approved(key: str, now: datetime, n: int) -> None:
    _DAY_COUNT[key] = (now.date().isoformat(), _approved_today(key, now) + n)


def check_account(db, acc, now: Optional[datetime] = None) -> Dict[str, Any]:
    """
    Один проход по «Запросам» (и «Скрытым запросам», если пора). Коммитит сам.
    Итог: {approved: [..], notify: текст владельцу | None, error: текст | None}.
    """
    now = now or _now()
    result: Dict[str, Any] = {"approved": [], "notify": None, "error": None}
    acc.last_check_at = now
    if not acc.session_enc:
        acc.status = St.RELOGIN
        acc.last_error = "Нет сохранённого входа. Нажмите «Войти заново»."
        db.commit()
        result["error"] = acc.last_error
        return result
    key = str(acc.id)
    folders: List[Tuple[str, str]] = []
    if acc.accept_requests:
        folders.append(("requests", "direct_v2/pending_inbox/"))
    hidden_due = time.monotonic() - _LAST_HIDDEN.get(key, 0.0) >= HIDDEN_INTERVAL_SECONDS - 5
    if acc.accept_hidden and hidden_due:
        folders.append(("hidden", "direct_v2/spam_inbox/"))
    if not folders:
        acc.next_check_at = now + timedelta(seconds=INTERVAL_SECONDS)
        db.commit()
        return result
    try:
        cl = make_client()
        cl.set_settings(decrypt_settings(acc.session_enc))
        left = min(MAX_APPROVE_PER_CHECK, max(0, DAILY_APPROVE_MAX - _approved_today(key, now)))
        for folder, endpoint in folders:
            if folder == "hidden":
                _LAST_HIDDEN[key] = time.monotonic()
            for t in _threads(cl, endpoint):
                if left <= 0:
                    break
                tid = t.get("thread_id") or t.get("thread_v2_id")
                if not tid or not _personal(t):
                    continue
                if cl.direct_pending_approve(tid):
                    left -= 1
                    result["approved"].append({"username": _peer(t), "folder": folder,
                                               "at": now.isoformat()})
                else:
                    logger.warning(f"[IG-REQ] @{acc.username}: Instagram не принял запрос {tid} ({folder})")
        try:
            acc.session_enc = encrypt_settings(cl.get_settings())   # обновлённые cookies
        except Exception:
            pass
        acc.last_ok_at = now
        acc.fail_count = 0
        acc.last_error = None
        acc.next_check_at = now + timedelta(seconds=int(INTERVAL_SECONDS * random.uniform(0.85, 1.15)))
        if result["approved"]:
            _count_approved(key, now, len(result["approved"]))
            acc.approved_total = int(acc.approved_total or 0) + len(result["approved"])
            acc.last_approved_at = now
            acc.last_approved = (list(reversed(result["approved"])) + list(acc.last_approved or []))[:50]
        db.commit()
        return result
    except Exception as e:
        db.rollback()
        names = _exc_names(e)
        msg = human_error(e)
        acc.last_check_at = now
        acc.last_error = msg
        acc.fail_count = int(acc.fail_count or 0) + 1
        if names & _SESSION_LOST:
            acc.status = St.RELOGIN
            acc.next_check_at = None
            result["notify"] = ("⚠️ Instagram завершил вход для авто-принятия «Запросов» (@{u}). "
                                "Новые клиенты из «Запросов» снова остаются без ответа. "
                                "Войдите заново: «Каналы» → Instagram → «Новые клиенты из Запросов».").format(
                u=acc.username or "аккаунт")
        else:
            base = 300 if names & _SLOW_DOWN else 60
            delay = min(MAX_BACKOFF_SECONDS, base * (2 ** min(acc.fail_count - 1, 5)))
            acc.next_check_at = now + timedelta(seconds=delay)
        logger.warning(f"[IG-REQ] check {key[:8]} @{acc.username}: {type(e).__name__}: {str(e)[:200]}")
        db.commit()
        result["error"] = msg
        return result


def _schedule_poll(db, agent_id) -> None:
    """Сразу переопросить Instagram агента: принятый диалог уже в «Основных»."""
    from backend.models.agent_connector import AgentConnector
    from backend.core import instagram_poller
    con = db.query(AgentConnector).filter(
        AgentConnector.agent_config_id == agent_id,
        AgentConnector.toolkit == "instagram",
        AgentConnector.status == "connected",
    ).first()
    if con is not None:
        instagram_poller.schedule_due(con.id, datetime.utcnow() + timedelta(seconds=2))


def run_due(now: Optional[datetime] = None, limit: int = 20) -> List[Tuple[Any, str]]:
    """Проверить аккаунты, у которых подошёл срок. Возвращает [(agent_id, текст владельцу)]."""
    from backend.models.agent_config import AgentConfig
    from backend.models.user import User
    now = now or _now()
    notices: List[Tuple[Any, str]] = []
    db = _session()
    try:
        rows = db.query(AgentIgRequestsAccount.id).filter(
            AgentIgRequestsAccount.status == St.ACTIVE,
            (AgentIgRequestsAccount.next_check_at.is_(None)) | (AgentIgRequestsAccount.next_check_at <= now),
        ).order_by(AgentIgRequestsAccount.next_check_at.asc().nullsfirst()).limit(limit).all()
        for (acc_id,) in rows:
            acc = _by_id(db, acc_id)
            if acc is None or acc.status != St.ACTIVE:
                continue
            user = db.query(User).filter(User.id == acc.user_id).first()
            agent = db.query(AgentConfig).filter(AgentConfig.id == acc.agent_config_id).first()
            try:
                can = bool(user and agent and user.has_agent_chat_access())
            except Exception:
                can = False
            if not can:
                acc.next_check_at = now + timedelta(minutes=30)
                db.commit()
                continue
            res = check_account(db, acc, now)
            if res.get("approved"):
                logger.info(f"[IG-REQ] @{acc.username}: принято {len(res['approved'])}: "
                            + ", ".join("@" + (r.get("username") or "?") for r in res["approved"]))
                try:
                    _schedule_poll(db, acc.agent_config_id)
                except Exception as e:
                    logger.warning(f"[IG-REQ] schedule poll failed: {e}")
            if res.get("notify"):
                notices.append((acc.agent_config_id, res["notify"]))
    finally:
        db.close()
    return notices


async def _notify(agent_id, text_: str) -> None:
    from backend.models.agent_config import AgentConfig
    from backend.services.owner_notifications import _send
    db = _session()
    try:
        agent = db.query(AgentConfig).filter(AgentConfig.id == agent_id).first()
        if agent is not None:
            await _send(agent, db, text_)
    except Exception as e:
        logger.warning(f"[IG-REQ] owner notify failed: {e}")
    finally:
        db.close()


async def start_loop(step: float = LOOP_STEP_SECONDS) -> None:
    if not available():
        logger.info(f"[IG-REQ] disabled: {unavailable_reason()}")
        return
    logger.info(f"[IG-REQ] started (requests every {INTERVAL_SECONDS}s, hidden every {HIDDEN_INTERVAL_SECONDS}s)")
    while True:
        try:
            notices = await asyncio.to_thread(run_due)
            for agent_id, text_ in notices:
                await _notify(agent_id, text_)
        except Exception as e:
            logger.error(f"[IG-REQ] loop error: {e}", exc_info=True)
        await asyncio.sleep(step)
