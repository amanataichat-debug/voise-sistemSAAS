"""
FastAPI application initialization for WellcomeAI.
This file configures all application components: routes, middleware, logging, etc.
🆕 v2.0: Added Conversations API support
✅ v2.1: Added Email Verification API support
✅ v2.2: Added Embeds API support (embeddable pages)
✅ v2.3: Added Google Gemini Live API support
✅ v2.4: Added Gemini Assistants CRUD API support
✅ v2.5: Added CRM (Contacts) API support
✅ v2.6: Fixed UTM parameters preservation in redirect
✅ v2.7: Added Task Scheduler for automated calls (simplified startup)
🆕 v3.0: Added xAI Grok Voice Agent API support
"""
import os
import re
import asyncio
import fcntl
import time
import gc
from urllib.parse import urlencode
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, FileResponse
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from backend.core.config import settings
from backend.core.logging import setup_logging, get_logger
from backend.api import (
    auth, users, assistants, files, websocket, healthcheck, 
    subscriptions, subscription_logs, admin, 
    knowledge_base, payments, voximplant, conversations,
    email_verification,
    embeds,
    gemini_ws,  # ✅ Gemini WebSocket API
    gemini_assistants,  # ✅ Gemini Assistants CRUD API
    grok_ws,  # 🆕 v3.0: Grok WebSocket API
    grok_assistants,  # 🆕 v3.0: Grok Assistants CRUD API
    cartesia_assistants,  # 🆕 v4.0: Cartesia Assistants CRUD API
    yandex_assistants,  # 🆕 Yandex Assistants CRUD API (SpeechKit Realtime)
    fish_assistants,  # 🆕 Fish Assistants CRUD API (Fish Audio TTS)
    fish_ws,  # 🆕 Fish voice WebSocket: /ws/fish/{id} (OpenAI Realtime текст + Fish Audio)
    eleven_assistants,  # Eleven Assistants CRUD API (OpenAI Realtime текст + ElevenLabs TTS, кыргызский по умолчанию)
    eleven_ws,  # Eleven voice WebSocket: /ws/eleven/{id}
    owner_voice_ws,  # Голосовой режим оркестратора: /ws/agent-voice (Gemini Live + оркестратор)
    demo_voice,  # Демо голосового агента для посторонних: /ws/demo-voice + Telegram-бот демо (без базы)
    sip_gateway,  # 📞 Собственная SIP-телефония (шлюз Asterisk + мост)
    wa_call_gateway,  # 📞 Звонки WhatsApp голосового агента (свой шлюз wa-call-1)
    translate_assistants,  # 🆕 v1.0: Translate Assistants CRUD API
    translate_ws,  # 🆕 v1.0: Translate WebSocket API
    contacts,  # ✅ CRM API
    functions,
    voximplant_settings,
    telephony,
    llm_streaming,  # ✅ LLM Streaming + Agent Config API
    agent,  # ✅ v5.0: Voksy AI Agent API
    agent_telegram,  # ✅ v2.2: Agent Telegram bot integration
    agent_telegram_account,  # ✅ Личный Telegram-аккаунт агента (MTProto)
    agent_whatsapp,  # ✅ WhatsApp агента (Evolution API, wa-gateway-1)
    agent_wa_calls,  # 📞 Звонки WhatsApp агента: подключение по QR и выключатель в кабинете
    agent_ig_requests,  # Instagram: авто-принятие «Запросов на переписку» (неофициальный вход)
    credits,  # ✅ Система кредитов оркестратора
)
from backend.models.base import create_tables
from backend.db.session import engine
from backend.core.scheduler import start_subscription_checker
from backend.core.task_scheduler import start_task_scheduler  # ✅ Task Scheduler
from backend.core.telegram_user_poller import start_telegram_user_poller  # ✅ Поллер личного Telegram агента
from backend.core.instagram_poller import start_instagram_poller  # ✅ Поллер Instagram DM агента
from backend.services.subscription_blocker import start_subscription_blocker  # ✅ Agent subscription blocker
from backend.api.partners import router as partners_router

# Alembic для миграций
from alembic.config import Config as AlembicConfig
from alembic import command as alembic_command

# ✅ ОПЦИОНАЛЬНЫЙ ИМПОРТ psutil
try:
    import psutil
    PSUTIL_AVAILABLE = True
except ImportError:
    PSUTIL_AVAILABLE = False

# Инициализация модульной системы функций
from backend.functions import discover_functions
discover_functions()

# Setup logging system
setup_logging()
logger = get_logger(__name__)

# Create and configure FastAPI application
# Уведомления о записях на телефон мастеру, администраторам и владельцу (01.12.2026): события сессии БД
try:
    from backend.services import booking_alerts as _booking_alerts
    _booking_alerts.install()
except Exception as _e:  # не мешаем старту
    logger.warning(f"booking alerts not installed: {_e}")

app = FastAPI(
    title="WellcomeAI - SaaS Voice Assistant",
    description="API for managing personalized voice assistants based on OpenAI, Google Gemini and xAI Grok",
    version="3.0.0",  # 🆕 Обновлена версия
    docs_url="/api/docs" if not settings.PRODUCTION else None,
    redoc_url="/api/redoc" if not settings.PRODUCTION else None,
    # Схема всех эндпоинтов (/openapi.json) в проде не публикуется: это карта всего API
    openapi_url="/openapi.json" if not settings.PRODUCTION else None,
)

if settings.PRODUCTION and settings.JWT_SECRET_KEY in ("", "change-this-in-production"):
    # С ключом по умолчанию любой может подписать себе токен входа под чужим аккаунтом
    get_logger(__name__).critical("🚨 JWT_SECRET_KEY не задан в env — токены можно подделать! Задайте длинный случайный ключ.")

# ============================================================================
# EXCEPTION HANDLERS
# ============================================================================

@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    detail = exc.detail
    if exc.status_code >= 500 and settings.PRODUCTION:
        # Текст внутренних ошибок (str(e): SQL, пути, имена сервисов) наружу не отдаём — только в лог
        logger.error(f"{exc.status_code} on {request.method} {request.url.path}: {detail}")
        detail = "Internal server error"
    return JSONResponse(
        status_code=exc.status_code,
        content={"message": detail},
        headers=getattr(exc, "headers", None),
    )

@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError):
    # pydantic v2 кладёт в ctx живые объекты исключений (ValueError) — json.dumps
    # на них падал, и клиент вместо JSON 422 получал страницу 500.
    details = []
    for err in exc.errors():
        e = dict(err)
        if e.get("ctx"):
            e["ctx"] = {k: str(v) for k, v in e["ctx"].items()}
        details.append(e)
    logger.warning(f"422 Validation error on {request.method} {request.url.path}: {details}")
    return JSONResponse(
        status_code=422,
        content={"message": "Validation error", "details": details}
    )

@app.exception_handler(Exception)
async def general_exception_handler(request: Request, exc: Exception):
    logger.error(f"Unhandled exception: {str(exc)}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"message": "Internal server error"}
    )

# ============================================================================
# MIDDLEWARE
# ============================================================================

# Setup CORS
origins = settings.CORS_ORIGINS.split(",") if isinstance(settings.CORS_ORIGINS, str) else settings.CORS_ORIGINS
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"]
)

# Счётчик голосовых сессий воркера (/ws/...): перезапуск по памяти ждёт, пока на воркере нет звонков
# (backend/core/worker_memory.py, 03.12.2026)
from backend.core.worker_memory import VoiceSessionCounter
app.add_middleware(VoiceSessionCounter)

# ---------------------------------------------------------------------------
# Безопасность (06.11.2026): заголовки ответа и ограничение частоты попыток входа
# ---------------------------------------------------------------------------
# Страницы, которые встраиваются на чужие сайты во фрейм — им запрет фреймов не ставим
# voice-live.html — Telegram Mini App: Telegram Web открывает её во фрейме
_FRAMEABLE = re.compile(r"^/(embed/|static/(widget|voice-live|[a-z-]*-test)\.html)")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    h = response.headers
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    path = request.url.path
    if settings.PRODUCTION:
        h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    # Кабинет нельзя показать в чужом фрейме (защита от «кликджекинга»)
    if (path.startswith("/static/") and path.endswith(".html") or path == "/") and not _FRAMEABLE.match(path):
        h.setdefault("X-Frame-Options", "SAMEORIGIN")
    # Кабинет, тестовые страницы и виджеты не должны попадать в Google/Яндекс (SEO 07.11.2026)
    if (path.startswith("/static/") and path.endswith(".html") and path not in PUBLIC_STATIC_PAGES) \
            or path.startswith("/embed/") or path.startswith("/api/"):
        h.setdefault("X-Robots-Tag", "noindex, nofollow")
    return response


# Клиенты должны видеть только наш домен (01.12.2026): служебный адрес Render
# (*.onrender.com) попадал к клиентам — после оплаты Finik (HOST_URL), из старых
# ссылок — и кабинет открывался на нём. Страницы с такого адреса перекидываем
# на PUBLIC_SITE_URL (по умолчанию https://voksyai.online). /api, /ws, /media
# не трогаем: на служебный адрес ходят вебхуки Telegram, мост SIP, шлюзы.
_CANONICAL_SKIP = ("/api/", "/ws/", "/media/", "/.well-known/", "/health", "/status", "/download/")


def _canonical_base() -> str:
    if os.getenv("CANONICAL_REDIRECT", "1") == "0":
        return ""
    return (os.getenv("PUBLIC_SITE_URL") or "https://voksyai.online").rstrip("/")


@app.middleware("http")
async def canonical_host_redirect(request: Request, call_next):
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if request.method in ("GET", "HEAD") and host.endswith(".onrender.com"):
        path = request.url.path
        base = _canonical_base()
        if base and not path.startswith(_CANONICAL_SKIP) and path not in ("/api", "/ws"):
            target = base + path + (("?" + request.url.query) if request.url.query else "")
            return RedirectResponse(target, status_code=301)
    return await call_next(request)


# Попытки входа / регистрации / сброса пароля / кода из письма: не больше N за окно с одного IP.
# Счётчик в памяти воркера (их несколько) — это защита от перебора, а не точный лимит.
_AUTH_LIMITS = {
    "/api/auth/login": (20, 300),
    "/api/auth/register": (10, 3600),
    "/api/auth/reset-password": (5, 900),
    "/api/auth/reset-password-confirm": (10, 900),
    "/api/email-verification/verify": (20, 900),
    "/api/email-verification/send": (6, 900),
    "/api/email-verification/resend": (6, 900),
}
_auth_hits = {}


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.client.host if request.client else "?"


@app.middleware("http")
async def auth_rate_limit(request: Request, call_next):
    if request.method == "POST":
        rule = _AUTH_LIMITS.get(request.url.path.rstrip("/"))
        if rule:
            limit, window = rule
            now = time.monotonic()
            key = (request.url.path, _client_ip(request))
            hits = [t for t in _auth_hits.get(key, ()) if now - t < window]
            if len(hits) >= limit:
                retry = int(window - (now - hits[0])) + 1
                logger.warning(f"🚫 Rate limit {request.url.path} for {key[1]}")
                return JSONResponse(status_code=429, headers={"Retry-After": str(retry)},
                                    content={"message": "Слишком много попыток. Попробуйте через несколько минут."})
            hits.append(now)
            _auth_hits[key] = hits
            if len(_auth_hits) > 20000:  # не даём словарю расти бесконечно
                _auth_hits.clear()
    return await call_next(request)


# Сотрудники кабинета (ветка 1811-niche-admin-speed, services/team_service.py): токен сотрудника открывает
# ТОЛЬКО пути из team_service.STAFF_RULES по его разделам — всё остальное 403 до эндпоинта (новый
# эндпоинт сотруднику закрыт, пока его явно не добавят в правила). Выключенный / удалённый сотрудник
# или сменённый пароль — 401. Вход, регистрация и подтверждение почты не проверяются: лендинг шлёт
# туда сохранённый токен, и сотрудник не смог бы войти владельцем на том же телефоне.
_STAFF_GUARD_SKIP = ("/api/auth/", "/api/email-verification/", "/api/public/")


@app.middleware("http")
async def staff_access_guard(request: Request, call_next):
    path = request.url.path
    if path.startswith("/api/"):
        # Журнал действий (services/activity.py) пишет IP того, кто сделал действие
        from backend.services.activity import REQUEST_IP
        REQUEST_IP.set(_client_ip(request))
    if not path.startswith("/api/") or path.startswith(_STAFF_GUARD_SKIP):
        return await call_next(request)
    auth = request.headers.get("authorization") or ""
    if auth[:7].lower() != "bearer ":
        return await call_next(request)
    try:
        import jwt as _jwt
        payload = _jwt.decode(auth[7:].strip(), settings.JWT_SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except Exception:
        return await call_next(request)  # неверный токен — эндпоинт сам ответит 401
    sid = payload.get("staff") if isinstance(payload, dict) else None
    if not sid:
        return await call_next(request)
    from backend.services import team_service
    try:
        snap = await team_service.snapshot_async(sid)
    except Exception as e:
        logger.error(f"staff guard: {e}")
        return JSONResponse(status_code=503, content={"detail": "staff_check_failed",
                                                      "message": "Не удалось проверить доступ. Попробуйте ещё раз."})
    err = team_service.session_error(snap, payload.get("sub"), payload.get("stv"))
    if err:
        return JSONResponse(status_code=401, content={"detail": err, "message": team_service.SESSION_MESSAGES.get(err)})
    if not team_service.staff_allowed(snap["permissions"], request.method, path):
        logger.info(f"🚫 staff {str(sid)[:8]} {request.method} {path}")
        return JSONResponse(status_code=403, content={
            "detail": "staff_forbidden",
            "message": "Этот раздел вам не открыт. Доступы выдаёт владелец кабинета."})
    return await call_next(request)


# ✅ DEBUG: API access log — uvicorn access-логи отключены в logging.py,
# поэтому без этого middleware в логах Render не видно даже факта прихода запроса.
@app.middleware("http")
async def api_access_log(request: Request, call_next):
    if not request.url.path.startswith("/api/"):
        return await call_next(request)

    start_time = time.monotonic()
    logger.info(f"➡️ {request.method} {request.url.path}")
    try:
        response = await call_next(request)
    except Exception:
        elapsed = time.monotonic() - start_time
        logger.error(f"⬅️ {request.method} {request.url.path} raised after {elapsed:.2f}s", exc_info=True)
        raise
    elapsed = time.monotonic() - start_time
    logger.info(f"⬅️ {request.method} {request.url.path} → {response.status_code} in {elapsed:.2f}s")
    return response

# Resource monitoring middleware (optional, requires psutil)
if PSUTIL_AVAILABLE:
    @app.middleware("http")
    async def monitor_resources(request: Request, call_next):
        """Monitor memory usage for each request"""
        # Пропускаем health checks и статику
        if request.url.path in ["/health", "/api/health"] or request.url.path.startswith("/static") or request.url.path.startswith("/embed"):
            return await call_next(request)
        
        try:
            # Проверяем память перед запросом
            process = psutil.Process()
            memory_before = process.memory_info().rss / 1024 / 1024  # MB
            
            response = await call_next(request)
            
            # Проверяем память после запроса
            memory_after = process.memory_info().rss / 1024 / 1024  # MB
            memory_diff = memory_after - memory_before
            
            # Логируем если использование памяти высокое
            if memory_after > 500:  # 500 MB
                logger.warning(f"High memory usage: {memory_after:.2f} MB (diff: {memory_diff:.2f} MB)")
                # gc.collect() здесь убран (23.11.2026): полная сборка мусора в общем цикле событий замораживала
                # звук идущих звонков до 1,6 с (сторож цикла, звонок c3847245: app.py:316 monitor_resources).
                # Python собирает мусор сам; объекты старта заморожены gc.freeze() в конце startup_event.
            
            # Добавляем заголовок с информацией о памяти (только в development)
            if not settings.PRODUCTION:
                response.headers["X-Memory-Usage"] = f"{memory_after:.2f} MB"
            
            return response
        except Exception as e:
            # НЕ перезапускаем запрос: тело уже прочитано, повторный call_next
            # зависал в ожидании тела на ~10 минут и дублировал выполнение POST.
            logger.error(f"Error in resource monitoring: {e}")
            raise
else:
    logger.warning("psutil not available - memory monitoring disabled")

# ============================================================================
# ROUTE REGISTRATION
# ============================================================================

# Подключаем все API роутеры
app.include_router(auth.router, prefix="/api/auth", tags=["Authentication"])
app.include_router(users.router, prefix="/api/users", tags=["Users"])
app.include_router(assistants.router, prefix="/api/assistants", tags=["Assistants"])
app.include_router(gemini_assistants.router, prefix="/api/gemini-assistants", tags=["Gemini Assistants"])
app.include_router(grok_assistants.router, prefix="/api/grok-assistants", tags=["Grok Assistants"])  # 🆕 v3.0
app.include_router(cartesia_assistants.router, prefix="/api/cartesia-assistants", tags=["Cartesia Assistants"])  # 🆕 v4.0
app.include_router(yandex_assistants.router, prefix="/api/yandex-assistants", tags=["Yandex Assistants"])  # 🆕 Yandex SpeechKit Realtime
app.include_router(fish_assistants.router, prefix="/api/fish-assistants", tags=["Fish Assistants"])  # 🆕 Fish Audio TTS
app.include_router(eleven_assistants.router, prefix="/api/eleven-assistants", tags=["Eleven Assistants"])  # ElevenLabs TTS
app.include_router(translate_assistants.router, prefix="/api/translate-assistants", tags=["Translate Assistants"])  # 🆕 v1.0
app.include_router(files.router, prefix="/api/files", tags=["Files"])
app.include_router(gemini_ws.router, tags=["Gemini WebSocket"])  # BEFORE websocket.router — /ws/llm-stream must match before /ws/{assistant_id}
app.include_router(translate_ws.router, tags=["Translate WebSocket"])  # BEFORE websocket.router — /ws/translate/{id} must match before /ws/{assistant_id}
app.include_router(fish_ws.router, tags=["Fish WebSocket"])  # BEFORE websocket.router — /ws/fish/{id} must match before /ws/{assistant_id}
app.include_router(eleven_ws.router, tags=["Eleven WebSocket"])  # BEFORE websocket.router — /ws/eleven/{id}
app.include_router(owner_voice_ws.router, tags=["Owner Voice WebSocket"])  # BEFORE websocket.router — /ws/agent-voice
app.include_router(demo_voice.router, tags=["Demo Voice"])  # BEFORE websocket.router — /ws/demo-voice (демо без базы)
app.include_router(sip_gateway.router, tags=["SIP Gateway"])  # BEFORE websocket.router — /ws/sip/{call_id} and /ws/sip-gateway/control must match before /ws/{assistant_id}
app.include_router(wa_call_gateway.router, tags=["WhatsApp Calls"])  # BEFORE websocket.router — /ws/wa-call-gateway/control
app.include_router(websocket.router, tags=["WebSocket"])
app.include_router(grok_ws.router, tags=["Grok WebSocket"])  # 🆕 v3.0
app.include_router(healthcheck.router, tags=["Health"])
app.include_router(subscriptions.router, prefix="/api/subscriptions", tags=["Subscriptions"])
app.include_router(subscription_logs.router, prefix="/api/subscription-logs", tags=["Subscription Logs"])
app.include_router(admin.router, prefix="/api/admin", tags=["Admin"])
from backend.api import admin_clients as admin_clients_api  # админка «Клиенты»: список, сводка, вход в кабинет клиента
app.include_router(admin_clients_api.router, prefix="/api/admin", tags=["Admin"])
from backend.api import business as business_api  # профиль бизнеса: ниша → модули, каталог, воронка, бот
app.include_router(business_api.router, prefix="/api/business", tags=["Business"])
from backend.api import booking as booking_api  # онлайн-запись: календарь владельца и запись клиентов по ссылке
app.include_router(booking_api.router, prefix="/api/booking", tags=["Booking"])
app.include_router(booking_api.public_router, prefix="/api/public/booking", tags=["Booking"])
from backend.api import webchat as webchat_api
app.include_router(webchat_api.public_router, prefix="/api/public/chat", tags=["Web chat"])
app.include_router(booking_api.waitlist_public_router, prefix="/api/public/waitlist", tags=["Booking"])   # /w/<токен>
from backend.api import client_cabinet as client_cabinet_api  # «Мои записи» клиента салона по ссылке /m/<токен> (шаг 2.5)
app.include_router(client_cabinet_api.router, prefix="/api/public/client", tags=["Booking"])
app.include_router(booking_api.media_router, tags=["Booking"])   # /media/salon/{id} — фото салона и мастеров
from backend.api import analytics as analytics_api  # аналитика: отчёт за период, виджеты главной, CSV
app.include_router(analytics_api.router)
from backend.api import team as team_api  # сотрудники кабинета: вход по почте, права, место 150 сом/мес
app.include_router(team_api.router)
from backend.api import orders as orders_api  # заказы магазинов и доставки: из переписки, статусы, склад
app.include_router(orders_api.router)
from backend.api import finance as finance_api  # доходы, расходы (аренда, зарплаты), прибыль — только владелец
app.include_router(finance_api.router)
from backend.api import cashbox as cashbox_api  # касса салона: смены администраторов, оплата визита, возвраты (шаг 3.1)
app.include_router(cashbox_api.router, prefix="/api/cash", tags=["Cash"])
from backend.api import payroll as payroll_api  # зарплата мастеров v2: ведомость, выходы, авансы/штрафы/премии, выплаты (шаг 3.3)
app.include_router(payroll_api.router, prefix="/api/payroll", tags=["Payroll"])
from backend.api import salon_manager as salon_manager_api  # ИИ-управляющий салона: отчёты, одобрение, сценарии; push
app.include_router(salon_manager_api.router)
app.include_router(salon_manager_api.push_router)
from backend.api import beauty as beauty_api  # Voksy Beauty 1.7: журнал действий, главная салона
app.include_router(beauty_api.router)
app.include_router(beauty_api.review_public_router)   # /api/public/review/{token} — «Оцените визит» по ссылке
app.include_router(knowledge_base.router, prefix="/api/knowledge-base", tags=["Knowledge Base"])
app.include_router(payments.router, prefix="/api/payments", tags=["Payments"])
app.include_router(voximplant.router, prefix="/api/voximplant", tags=["Voximplant"])
app.include_router(partners_router, prefix="/api/partners", tags=["Partners"])
app.include_router(conversations.router, prefix="/api/conversations", tags=["Conversations"])
app.include_router(contacts.router, prefix="/api/contacts", tags=["CRM"])
app.include_router(email_verification.router, prefix="/api/email-verification", tags=["Email Verification"])
app.include_router(embeds.router, tags=["Embeds"])
app.include_router(functions.router, prefix="/api/functions", tags=["Functions"])
app.include_router(voximplant_settings.router, prefix="/api/users", tags=["Voximplant Settings"])
app.include_router(telephony.router, prefix="/api/telephony", tags=["Telephony"])
app.include_router(llm_streaming.router, tags=["LLM Streaming"])  # endpoints have /api/llm/ prefix built-in
app.include_router(agent.router, prefix="/api/agent", tags=["Agent"])  # ✅ v5.0: Voksy AI Agent
app.include_router(agent_telegram.router, prefix="/api/agent/telegram", tags=["Agent Telegram"])  # ✅ v2.2
app.include_router(agent_telegram_account.router, prefix="/api/agent/telegram-account", tags=["Agent Telegram Account"])  # ✅ Личный TG-аккаунт агента
app.include_router(agent_wa_calls.router, prefix="/api/agent/wa-calls", tags=["Agent WhatsApp Calls"])  # 📞 звонки WhatsApp: QR, вкл/выкл
app.include_router(agent_ig_requests.router, prefix="/api/agent/instagram-requests", tags=["Agent Instagram Requests"])  # Instagram: принимать «Запросы», чтобы бот видел новых клиентов
app.include_router(agent_whatsapp.router, prefix="/api/agent/whatsapp", tags=["Agent WhatsApp"])  # ✅ WhatsApp агента (QR, настройки)
app.include_router(agent_whatsapp.webhook_router, prefix="/api/whatsapp", tags=["WhatsApp Webhook"])  # ✅ Webhook Evolution API
from backend.api import inbox as inbox_api  # инбокс: общий чат по WhatsApp/Telegram/Instagram (ветка 0411-inbox)
app.include_router(inbox_api.router, prefix="/api/inbox", tags=["Inbox"])
from backend.api import wallet as wallet_api  # кошелёк в сомах (prefix /api/wallet встроен)
app.include_router(wallet_api.router, tags=["Wallet"])
from backend.api import dashboard as dashboard_api  # сводка для главной кабинета (prefix /api/dashboard встроен)
app.include_router(dashboard_api.router, tags=["Dashboard"])
app.include_router(credits.router, tags=["Credits"])  # ✅ Кредиты оркестратора (prefix /api/credits встроен)

# ============================================================================
# STATIC FILES
# ============================================================================

def ensure_static_directories():
    """Ensure static directories exist"""
    try:
        static_dir = os.path.join(os.getcwd(), "backend/static")
        if not os.path.exists(static_dir):
            os.makedirs(static_dir, exist_ok=True)
            logger.info(f"Created static directory at {static_dir}")

        js_dir = os.path.join(static_dir, "js")
        if not os.path.exists(js_dir):
            os.makedirs(js_dir, exist_ok=True)
            logger.info(f"Created js directory at {js_dir}")
        
        return static_dir, js_dir
    except Exception as e:
        logger.error(f"Error creating static directories: {e}")
        # Fallback to current directory
        return os.getcwd(), os.getcwd()

static_dir, js_dir = ensure_static_directories()

@app.get("/static/voice_llm_interface.html", include_in_schema=False)
async def voice_interface_redirect(request: Request):
    """JARVIS закрыт — старый адрес ведёт на «Голосовые ассистенты»."""
    return RedirectResponse(url="/static/voice-assistants.html")

# Закрытые страницы кабинета → «Голосовые ассистенты» (дизайн-система, этапы 2–3).
# В кабинете остались только ассистенты ElevenLabs: страницы других провайдеров,
# отдельная база знаний (теперь она у каждого ассистента), переводчик и JARVIS
# закрыты. Старые ссылки: ?id=<uuid> (ассистент ElevenLabs откроется), ?mode=create.
LEGACY_ASSISTANT_PAGES = (
    "agents.html",
    "gemini-agents.html",
    "fish-agents.html",
    "eleven-agents.html",
    "grok-agents.html",
    "fish-test.html",
    "knowledge-base.html",
    "translate.html",
    "voice_llm_interface/",
    "voice_llm_interface/index.html",
    "voice_llm_interface/jarvis-ui.html",
)


async def _legacy_assistant_redirect(request: Request) -> RedirectResponse:
    params = {}
    assistant_id = request.query_params.get("id")
    if assistant_id:
        params["id"] = assistant_id
    elif request.query_params.get("mode") == "create":
        params["new"] = "1"
    url = "/static/voice-assistants.html"
    return RedirectResponse(url=url + ("?" + urlencode(params) if params else ""))


for _page in LEGACY_ASSISTANT_PAGES:
    app.add_api_route(f"/static/{_page}", _legacy_assistant_redirect, methods=["GET"], include_in_schema=False)

class _CabinetStaticFiles(StaticFiles):
    """
    Статика кабинета с правильным кэшированием.

    StaticFiles отдаёт только ETag и Last-Modified, без Cache-Control. Браузер
    в таком случае кэширует файл эвристически и может НЕ перепроверять его —
    после деплоя пользователь получает новый HTML и старый JS. Именно так
    сломалась база знаний у владельца: разметка с новыми вкладками, скрипт
    старый, вкладки не переключаются, список вечно «Загрузка…».

    Поэтому: страницам и скриптам кабинета — `no-cache` (кэш остаётся, но
    браузер каждый раз сверяет ETag и получает дешёвый 304, если файл не
    менялся). Файлам с хешем в имени (бандл лендинга `index-<hash>.js`) —
    длинный кэш: их имя меняется вместе с содержимым.
    """

    _HASHED = re.compile(r"-[0-9a-f]{8,}\.(js|css|woff2?|png|jpg|svg)$", re.I)
    _REVALIDATE = (".html", ".js", ".css", ".json", ".svg")

    # Служебные файлы, которые лежат в папке статики, но наружу отдаваться не должны:
    # заметки для ИИ-агентов с архитектурой (CLAUDE.md, claude-*.md), тестовые и старые страницы.
    # agent-api.md — публичная документация API, ссылка на неё есть в agent-api-docs.html.
    _DENY = re.compile(
        r"(^|/)(claude[^/]*\.md|[^/]*\.(py|pyc|sh|env|bak|log|map)|test[_-][^/]*|[^/]*_old[^/]*"
        r"|[^/]*_original[^/]*|yarik\.html|outbound-calls\.html|README[^/]*)$",
        re.I,
    )
    _ALLOW = {"agent-api.md"}

    async def get_response(self, path, scope):
        name = path.replace("\\", "/").lstrip("/")
        if name not in self._ALLOW and self._DENY.search(name):
            from starlette.exceptions import HTTPException as _StarletteHTTPException
            raise _StarletteHTTPException(status_code=404)
        return await super().get_response(path, scope)

    # Скорость кабинета (ветка 1811-niche-admin-speed). Раньше каждая страница при каждом переходе
    # перепроверяла на сервере 15–20 своих скриптов и стилей (no-cache → 304): на мобильной связи
    # Бишкек → Франкфурт это лишний круг 150–300 мс перед тем, как страница вообще начнёт работать.
    # Теперь сервер сам дописывает в HTML к каждому <script src> и <link href> на /static/*.js|css
    # метку содержимого ?v=h<10 hex> (хэш файла), а такие запросы отдаются immutable на год:
    # браузер и service worker берут их из кэша без сети, после деплоя метка меняется сама.
    # Ручные ?v=… в HTML больше не нужны (их метка заменяется на хэш).
    _ASSET_REF = re.compile(
        r'(<(?:script|link)\b[^>]*?\s(?:src|href)=")(/static/[^"?#]+\.(?:js|css))(?:\?v=[^"#]*)?(")', re.I)
    _CONTENT_V = re.compile(rb"(^|&)v=h[0-9a-f]{10}(&|$)")
    _asset_hashes: dict = {}
    _html_cache: dict = {}

    def _asset_version(self, url_path: str):
        rel = url_path[len("/static/"):]
        full = os.path.join(str(self.directory), rel)
        try:
            st = os.stat(full)
        except OSError:
            return None
        key = (full, st.st_mtime_ns, st.st_size)
        v = self._asset_hashes.get(key)
        if v is None:
            import hashlib
            with open(full, "rb") as fh:
                v = "h" + hashlib.sha1(fh.read()).hexdigest()[:10]
            self._asset_hashes[key] = v
        return v

    def _versioned_html(self, full_path: str, stat_result):
        """HTML с метками содержимого у скриптов и стилей; кэш по (файл, mtime, версии зависимостей)."""
        cached = self._html_cache.get(full_path)
        if cached and cached[0] == (stat_result.st_mtime_ns, stat_result.st_size):
            deps = tuple(self._asset_version(u) for u in cached[1])
            if deps == cached[2]:
                return cached[3], cached[4]
        with open(full_path, "rb") as fh:
            raw = fh.read().decode("utf-8", errors="replace")
        urls = []

        def _sub(m):
            v = self._asset_version(m.group(2))
            if not v:
                return m.group(0)
            urls.append(m.group(2))
            return f"{m.group(1)}{m.group(2)}?v={v}{m.group(3)}"

        body = self._ASSET_REF.sub(_sub, raw).encode("utf-8")
        import hashlib
        etag = '"' + hashlib.sha1(body).hexdigest()[:20] + '"'
        deps = tuple(self._asset_version(u) for u in urls)
        self._html_cache[full_path] = ((stat_result.st_mtime_ns, stat_result.st_size), urls, deps, body, etag)
        return body, etag

    def file_response(self, full_path, stat_result, scope, status_code=200):
        path = str(full_path)
        if path.lower().endswith(".html") and status_code == 200:
            try:
                from starlette.datastructures import Headers
                from starlette.responses import Response as _Resp
                body, etag = self._versioned_html(path, stat_result)
                headers = {"ETag": etag, "Cache-Control": "no-cache"}
                inm = Headers(scope=scope).get("if-none-match", "")
                if etag in [t.strip() for t in inm.split(",")]:
                    return _Resp(status_code=304, headers=headers)
                if scope.get("method") == "HEAD":
                    return _Resp(status_code=200, headers={**headers, "Content-Length": str(len(body))},
                                 media_type="text/html")
                return _Resp(content=body, status_code=200, headers=headers, media_type="text/html")
            except Exception as e:  # сбой разметки версий не должен ронять страницу
                logger.warning(f"[STATIC] asset versioning skipped for {path}: {e}")
        response = super().file_response(full_path, stat_result, scope, status_code=status_code)
        if self._HASHED.search(path) or path.lower().endswith(".woff2") or \
                self._CONTENT_V.search(scope.get("query_string", b"") or b""):
            # шрифты кабинета (static/fonts) не меняются под тем же именем: новый шрифт — новый файл;
            # ?v=h<хэш> — метка содержимого, которую сервер ставит в HTML (меняется вместе с файлом)
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif path.lower().endswith(self._REVALIDATE):
            response.headers["Cache-Control"] = "no-cache"
        return response


class _GzipTextAssets:
    """
    Сжатие страниц и скриптов кабинета (html/js/css/json/svg). bot.js — 100 КБ, conversations.html — 135 КБ:
    без сжатия на медленном канале каждая страница тянет их заново. Картинки, видео и аудио не
    трогаем: они уже сжаты, а gzip ломает Range-запросы. Запросы без Accept-Encoding: gzip — как раньше.
    """

    _EXT = (".html", ".js", ".css", ".json", ".svg")

    def __init__(self, inner):
        self.inner = inner
        self.gzip = GZipMiddleware(inner, minimum_size=1024)

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            path = scope.get("path", "").lower()
            if path.endswith(self._EXT) or path.endswith("/"):
                return await self.gzip(scope, receive, send)
        return await self.inner(scope, receive, send)

    def __getattr__(self, name):
        # Mount/StaticFiles ждут атрибуты внутреннего приложения (например, directory)
        return getattr(self.inner, name)


# Монтируем статику
_STATIC_FILES = None
try:
    _STATIC_FILES = _CabinetStaticFiles(directory=static_dir, html=True)   # им же версии ассетов страницы салона
    app.mount("/static", _GzipTextAssets(_STATIC_FILES), name="static")
    app.mount("/js", _GzipTextAssets(_CabinetStaticFiles(directory=js_dir)), name="js")
except Exception as e:
    logger.error(f"Error mounting static files: {e}")

# ============================================================================
# DATABASE INITIALIZATION FUNCTIONS
# ============================================================================

def background_jobs():
    """
    Фоновые циклы воркера (запускаются в отдельном потоке, backend/core/background_loop.py).
    Список вынесен в функцию, чтобы тест запуска (scripts/voice_tests/test_boot_jobs.py) проверял
    ровно то, что запускает сервер: 11.11.2026 планировщик задач падал NameError при старте,
    и ни один тест этого не видел.
    """
    from backend.services.weekly_jobs import start_weekly_jobs_loop
    from backend.services.whatsapp_inbound import start_sweep_loop as wa_sweep_loop
    from backend.services.signup_notify import start_signup_notify_loop
    from backend.services.booking_notify import start_booking_reminders_loop
    from backend.services.team_service import start_team_seats_loop
    from backend.services.chat_crm import start_loop as chat_crm_loop
    from backend.services.ig_requests_service import start_loop as ig_requests_loop
    from backend.core.background_loop import leader_only, job_lane
    from backend.core.worker_memory import monitor_loop as worker_memory_loop

    def one(factory, lane):
        # общий цикл: только в «главном» воркере (advisory-блокировка PostgreSQL) и в СВОЁМ потоке —
        # его синхронные запросы к БД не держат разбор входящих сообщений (30.11.2026, ответы через 3 минуты)
        return leader_only(job_lane(factory, lane))

    return [
        one(start_subscription_checker, "bg-subscriptions"),         # раз в час
        job_lane(lambda: start_task_scheduler(check_interval=30), "bg-scheduler"),  # задачи обзвона
        one(start_subscription_blocker, "bg-subscriptions-block"),   # каждые 5 мин
        start_telegram_user_poller,                                  # личный Telegram агента — поток переписки
        job_lane(start_instagram_poller, "bg-instagram"),            # Instagram DM агента
        one(start_weekly_jobs_loop, "bg-weekly"),                    # отчёты, ИИ-управляющий, касса, воронка, чистка
        job_lane(demo_voice.setup_demo_bot_on_startup, "bg-demo"),   # демо-бот: вебхук и кнопка Mini App
        one(wa_sweep_loop, "bg-wa-sweep"),                           # WhatsApp: неотвеченные после деплоя
        one(start_signup_notify_loop, "bg-signup"),                  # админу в Telegram: новая регистрация
        one(start_booking_reminders_loop, "bg-booking"),             # онлайн-запись: напоминания клиентам
        one(start_team_seats_loop, "bg-team"),                       # сотрудники: продление мест с кошелька
        one(chat_crm_loop, "bg-chat-crm"),                           # карточка клиента после переписки (не во время ответа)
        one(ig_requests_loop, "bg-ig-requests"),                     # Instagram: принять «Запросы», чтобы бот видел новых клиентов
        worker_memory_loop,                                          # память воркера: замер, перезапуск (каждый воркер)
    ]


def run_migrations():
    """Run database migrations"""
    try:
        # Проверяем существование alembic.ini
        alembic_ini_path = "alembic.ini"
        if not os.path.exists(alembic_ini_path):
            logger.warning(f"alembic.ini not found at {alembic_ini_path}")
            return
            
        alembic_cfg = AlembicConfig(alembic_ini_path)
        alembic_cfg.attributes["skip_logging_config"] = True  # не трогать логгеры приложения
        alembic_command.upgrade(alembic_cfg, "head")
        logger.info("✅ Database migrations applied successfully")
    except Exception as e:
        logger.error(f"❌ Error applying migrations: {str(e)}")
        # В продакшене не останавливаем приложение из-за ошибок миграции
        if not settings.PRODUCTION:
            raise


def create_elevenlabs_tables():
    """
    Create ElevenLabs tables and automatically add missing columns
    """
    try:
        from backend.models.base import Base
        from sqlalchemy import text, inspect
        
        logger.info("🔄 Creating ElevenLabs tables and checking missing columns...")
        
        # Создаем таблицы ElevenLabs
        Base.metadata.create_all(engine)
        
        # Автоматическая проверка и создание недостающих колонок
        inspector = inspect(engine)
        
        # Список колонок которые должны быть в таблице users
        required_columns = {
            'elevenlabs_api_key': 'VARCHAR NULL',
            # ✅ НОВОЕ v4.0: Webhook настройки для уведомлений о завершённых диалогах
            'webhook_url': 'VARCHAR(500) NULL',
            'webhook_enabled': 'BOOLEAN NOT NULL DEFAULT FALSE',
        }
        
        # Проверяем таблицу users
        try:
            if inspector.has_table('users'):
                columns = inspector.get_columns('users')
                existing_columns = {col['name']: col for col in columns}
                
                logger.info(f"📋 Found {len(existing_columns)} columns in users table")
                
                # Проверяем каждую требуемую колонку
                for column_name, column_definition in required_columns.items():
                    if column_name not in existing_columns:
                        logger.info(f"➕ Adding missing column: {column_name}")
                        
                        try:
                            with engine.connect() as conn:
                                trans = conn.begin()
                                try:
                                    conn.execute(text(f"ALTER TABLE users ADD COLUMN {column_name} {column_definition}"))
                                    trans.commit()
                                    logger.info(f"✅ Successfully added column: {column_name}")
                                except Exception as e:
                                    trans.rollback()
                                    if "already exists" not in str(e).lower():
                                        logger.error(f"❌ Failed to add column {column_name}: {str(e)}")
                                    
                        except Exception as conn_error:
                            logger.error(f"❌ Connection error adding column {column_name}: {str(conn_error)}")
                    else:
                        logger.info(f"✅ Column {column_name} already exists")
                        
            else:
                logger.warning("⚠️ Table 'users' not found, skipping column checks")
                
        except Exception as table_error:
            logger.error(f"❌ Error checking users table: {str(table_error)}")
        
        # Проверяем другие возможные недостающие таблицы
        required_tables = {}  # таблицы ElevenLabs Conversational AI больше не создаются (интеграция удалена)
        
        for table_name, model_class in required_tables.items():
            if not inspector.has_table(table_name):
                logger.info(f"➕ Creating missing table: {table_name}")
                try:
                    model_class.__table__.create(engine)
                    logger.info(f"✅ Successfully created table: {table_name}")
                except Exception as e:
                    logger.error(f"❌ Failed to create table {table_name}: {str(e)}")
            else:
                logger.info(f"✅ Table {table_name} already exists")
        
        logger.info("✅ ElevenLabs tables and columns setup completed")
        
    except Exception as e:
        logger.error(f"❌ Error creating ElevenLabs tables: {str(e)}")
        if not settings.PRODUCTION:
            raise


def create_gemini_tables():
    """
    Create Gemini assistant tables and check missing columns
    """
    try:
        from backend.models.gemini_assistant import GeminiAssistantConfig, GeminiConversation
        from backend.models.base import Base
        from sqlalchemy import text, inspect
        
        logger.info("🤖 Creating Gemini tables and checking missing columns...")
        
        # Создаем таблицы Gemini
        Base.metadata.create_all(engine)
        
        inspector = inspect(engine)
        
        # Проверяем таблицу users для gemini_api_key
        try:
            if inspector.has_table('users'):
                columns = inspector.get_columns('users')
                existing_columns = {col['name']: col for col in columns}
                
                if 'gemini_api_key' not in existing_columns:
                    logger.info("➕ Adding gemini_api_key column to users table...")
                    
                    try:
                        with engine.connect() as conn:
                            trans = conn.begin()
                            try:
                                conn.execute(text("ALTER TABLE users ADD COLUMN gemini_api_key VARCHAR NULL"))
                                trans.commit()
                                logger.info("✅ Successfully added gemini_api_key column")
                            except Exception as e:
                                trans.rollback()
                                if "already exists" not in str(e).lower():
                                    logger.error(f"❌ Failed to add gemini_api_key: {str(e)}")
                    except Exception as conn_error:
                        logger.error(f"❌ Connection error: {str(conn_error)}")
                else:
                    logger.info("✅ Column gemini_api_key already exists")
        except Exception as table_error:
            logger.error(f"❌ Error checking users table: {str(table_error)}")
        
        # Проверяем таблицы Gemini
        required_tables = {
            'gemini_assistant_configs': GeminiAssistantConfig,
            'gemini_conversations': GeminiConversation,
        }
        
        for table_name, model_class in required_tables.items():
            if not inspector.has_table(table_name):
                logger.info(f"➕ Creating missing table: {table_name}")
                try:
                    model_class.__table__.create(engine)
                    logger.info(f"✅ Successfully created table: {table_name}")
                except Exception as e:
                    logger.error(f"❌ Failed to create table {table_name}: {str(e)}")
            else:
                logger.info(f"✅ Table {table_name} already exists")
        
        logger.info("✅ Gemini tables and columns setup completed")
        
    except Exception as e:
        logger.error(f"❌ Error creating Gemini tables: {str(e)}")
        if not settings.PRODUCTION:
            raise


def create_grok_tables():
    """
    🆕 v3.0: Create Grok assistant tables and check missing columns
    """
    try:
        from backend.models.grok_assistant import GrokAssistantConfig, GrokConversation
        from backend.models.base import Base
        from sqlalchemy import text, inspect
        
        logger.info("🤖 Creating Grok tables and checking missing columns...")
        
        # Создаем таблицы Grok
        Base.metadata.create_all(engine)
        
        inspector = inspect(engine)
        
        # Проверяем таблицу users для grok_api_key
        try:
            if inspector.has_table('users'):
                columns = inspector.get_columns('users')
                existing_columns = {col['name']: col for col in columns}
                
                if 'grok_api_key' not in existing_columns:
                    logger.info("➕ Adding grok_api_key column to users table...")
                    
                    try:
                        with engine.connect() as conn:
                            trans = conn.begin()
                            try:
                                conn.execute(text("ALTER TABLE users ADD COLUMN grok_api_key VARCHAR NULL"))
                                trans.commit()
                                logger.info("✅ Successfully added grok_api_key column")
                            except Exception as e:
                                trans.rollback()
                                if "already exists" not in str(e).lower():
                                    logger.error(f"❌ Failed to add grok_api_key: {str(e)}")
                    except Exception as conn_error:
                        logger.error(f"❌ Connection error: {str(conn_error)}")
                else:
                    logger.info("✅ Column grok_api_key already exists")
        except Exception as table_error:
            logger.error(f"❌ Error checking users table: {str(table_error)}")
        
        # Проверяем таблицы Grok
        required_tables = {
            'grok_assistant_configs': GrokAssistantConfig,
            'grok_conversations': GrokConversation,
        }
        
        for table_name, model_class in required_tables.items():
            if not inspector.has_table(table_name):
                logger.info(f"➕ Creating missing table: {table_name}")
                try:
                    model_class.__table__.create(engine)
                    logger.info(f"✅ Successfully created table: {table_name}")
                except Exception as e:
                    logger.error(f"❌ Failed to create table {table_name}: {str(e)}")
            else:
                logger.info(f"✅ Table {table_name} already exists")
        
        logger.info("✅ Grok tables and columns setup completed")

    except Exception as e:
        logger.error(f"❌ Error creating Grok tables: {str(e)}")
        if not settings.PRODUCTION:
            raise


def create_cartesia_tables():
    """
    Create Cartesia assistant tables and check missing columns
    """
    try:
        from backend.models.cartesia_assistant import CartesiaAssistantConfig
        from backend.models.base import Base
        from sqlalchemy import text, inspect

        logger.info("🎵 Creating Cartesia tables and checking missing columns...")

        # Создаем таблицы Cartesia
        Base.metadata.create_all(engine)

        inspector = inspect(engine)

        # Проверяем таблицу users для cartesia_api_key
        try:
            if inspector.has_table('users'):
                columns = inspector.get_columns('users')
                existing_columns = {col['name']: col for col in columns}

                if 'cartesia_api_key' not in existing_columns:
                    logger.info("➕ Adding cartesia_api_key column to users table...")

                    try:
                        with engine.connect() as conn:
                            trans = conn.begin()
                            try:
                                conn.execute(text("ALTER TABLE users ADD COLUMN cartesia_api_key VARCHAR NULL"))
                                trans.commit()
                                logger.info("✅ Successfully added cartesia_api_key column")
                            except Exception as e:
                                trans.rollback()
                                if "already exists" not in str(e).lower():
                                    logger.error(f"❌ Failed to add cartesia_api_key: {str(e)}")
                    except Exception as conn_error:
                        logger.error(f"❌ Connection error: {str(conn_error)}")
                else:
                    logger.info("✅ Column cartesia_api_key already exists")
        except Exception as table_error:
            logger.error(f"❌ Error checking users table: {str(table_error)}")

        # Проверяем таблицу cartesia_assistant_configs
        if not inspector.has_table('cartesia_assistant_configs'):
            logger.info("➕ Creating missing table: cartesia_assistant_configs")
            try:
                CartesiaAssistantConfig.__table__.create(engine)
                logger.info("✅ Successfully created table: cartesia_assistant_configs")
            except Exception as e:
                logger.error(f"❌ Failed to create table cartesia_assistant_configs: {str(e)}")
        else:
            logger.info("✅ Table cartesia_assistant_configs already exists")

        logger.info("✅ Cartesia tables and columns setup completed")

    except Exception as e:
        logger.error(f"❌ Error creating Cartesia tables: {str(e)}")
        if not settings.PRODUCTION:
            raise


def ensure_dialog_indexes():
    """
    Индексы для страницы «Диалоги»: function_logs.conversation_id (подгрузка функций по
    сессиям), sip_calls.conversation_session_id (записи звонков), eleven_conversations
    (группировка сессий ассистента). CONCURRENTLY — без блокировки записи в таблицы.
    """
    statements = [
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_function_logs_conversation_id ON function_logs (conversation_id)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_sip_calls_conversation_session_id ON sip_calls (conversation_session_id)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_eleven_conversations_assistant_session "
        "ON eleven_conversations (assistant_id, session_id, created_at)",
        # Аналитика (ветка 1811-niche-admin-speed): сообщения клиента по времени, клиенты владельца по дате,
        # звонки агента по владельцу и дате
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_agent_wa_messages_contact_time "
        "ON agent_whatsapp_messages (agent_contact_id, created_at)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_agent_tg_messages_contact_time "
        "ON agent_telegram_messages (agent_contact_id, created_at)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_agent_ig_messages_contact_time "
        "ON agent_instagram_messages (agent_contact_id, created_at)",
        # короткий период (сегодня, неделя): сначала время, потом клиенты владельца
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_agent_wa_messages_created ON agent_whatsapp_messages (created_at)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_agent_tg_messages_created ON agent_telegram_messages (created_at)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_agent_ig_messages_created ON agent_instagram_messages (created_at)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_agent_contacts_user_created "
        "ON agent_contacts (user_id, created_at)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_agent_calls_user_created "
        "ON agent_calls (user_id, created_at)",
        "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_sip_calls_user_created "
        "ON sip_calls (user_id, created_at)",
    ]
    from sqlalchemy import text
    if engine.dialect.name != 'postgresql':
        return
    for ddl in statements:
        try:
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                conn.execute(text(ddl))
        except Exception as e:
            logger.warning(f"⚠️ Dialog index skipped ({ddl.split(' ON ')[0].split()[-1]}): {e}")
    logger.info("✅ Dialog indexes ready")


def create_eleven_tables():
    """Таблицы Eleven-ассистентов (OpenAI Realtime текстом + ElevenLabs TTS)."""
    try:
        from backend.models.base import Base
        from backend.models.eleven_assistant import ElevenAssistantConfig, ElevenConversation
        from backend.models.call_log import CallLog  # журналы разговоров (страница «Диалоги»)
        Base.metadata.create_all(engine, tables=[ElevenAssistantConfig.__table__, ElevenConversation.__table__,
                                                 CallLog.__table__], checkfirst=True)
        logger.info("✅ Eleven tables ready")
    except Exception as e:
        logger.error(f"❌ Error creating Eleven tables: {str(e)}")
        if not settings.PRODUCTION:
            raise


def create_fish_tables():
    """
    Create Fish assistant tables and check missing columns.

    Fish-ассистент: OpenAI Realtime (текст) + озвучка Fish Audio в хендлере
    backend/websockets/handler_fish.py; диалоги пишутся в fish_conversations.
    """
    try:
        from backend.models.fish_assistant import FishAssistantConfig, FishConversation
        from backend.models.base import Base
        from sqlalchemy import text, inspect

        logger.info("🐟 Creating Fish tables and checking missing columns...")

        # Создаем таблицы Fish
        Base.metadata.create_all(engine)

        inspector = inspect(engine)

        # Проверяем таблицу users для fish_api_key
        try:
            if inspector.has_table('users'):
                columns = inspector.get_columns('users')
                existing_columns = {col['name']: col for col in columns}

                if 'fish_api_key' not in existing_columns:
                    logger.info("➕ Adding fish_api_key column to users table...")

                    try:
                        with engine.connect() as conn:
                            trans = conn.begin()
                            try:
                                conn.execute(text("ALTER TABLE users ADD COLUMN fish_api_key VARCHAR NULL"))
                                trans.commit()
                                logger.info("✅ Successfully added fish_api_key column")
                            except Exception as e:
                                trans.rollback()
                                if "already exists" not in str(e).lower():
                                    logger.error(f"❌ Failed to add fish_api_key: {str(e)}")
                    except Exception as conn_error:
                        logger.error(f"❌ Connection error: {str(conn_error)}")
                else:
                    logger.info("✅ Column fish_api_key already exists")
        except Exception as table_error:
            logger.error(f"❌ Error checking users table: {str(table_error)}")

        # Проверяем таблицы Fish
        if not inspector.has_table('fish_assistant_configs'):
            logger.info("➕ Creating missing table: fish_assistant_configs")
            try:
                FishAssistantConfig.__table__.create(engine)
                logger.info("✅ Successfully created table: fish_assistant_configs")
            except Exception as e:
                logger.error(f"❌ Failed to create table fish_assistant_configs: {str(e)}")
        else:
            logger.info("✅ Table fish_assistant_configs already exists")

        # Журнал диалогов Fish (у conversations FK на assistant_configs — туда нельзя)
        if not inspector.has_table('fish_conversations'):
            logger.info("➕ Creating missing table: fish_conversations")
            try:
                FishConversation.__table__.create(engine)
                logger.info("✅ Successfully created table: fish_conversations")
            except Exception as e:
                logger.error(f"❌ Failed to create table fish_conversations: {str(e)}")
        else:
            logger.info("✅ Table fish_conversations already exists")

        logger.info("✅ Fish tables and columns setup completed")

    except Exception as e:
        logger.error(f"❌ Error creating Fish tables: {str(e)}")
        if not settings.PRODUCTION:
            raise


def create_yandex_tables():
    """
    Create Yandex assistant tables and check missing columns
    """
    try:
        from backend.models.yandex_assistant import YandexAssistantConfig, YandexConversation
        from backend.models.base import Base
        from sqlalchemy import text, inspect

        logger.info("🟡 Creating Yandex tables and checking missing columns...")

        # Создаем таблицы Yandex
        Base.metadata.create_all(engine)

        inspector = inspect(engine)

        # Проверяем таблицу users для yandex_api_key и yandex_folder_id
        try:
            if inspector.has_table('users'):
                columns = inspector.get_columns('users')
                existing_columns = {col['name']: col for col in columns}

                for column_name, column_definition in (
                    ('yandex_api_key', 'VARCHAR NULL'),
                    ('yandex_folder_id', 'VARCHAR(100) NULL'),
                ):
                    if column_name not in existing_columns:
                        logger.info(f"➕ Adding {column_name} column to users table...")

                        try:
                            with engine.connect() as conn:
                                trans = conn.begin()
                                try:
                                    conn.execute(text(f"ALTER TABLE users ADD COLUMN {column_name} {column_definition}"))
                                    trans.commit()
                                    logger.info(f"✅ Successfully added {column_name} column")
                                except Exception as e:
                                    trans.rollback()
                                    if "already exists" not in str(e).lower():
                                        logger.error(f"❌ Failed to add {column_name}: {str(e)}")
                        except Exception as conn_error:
                            logger.error(f"❌ Connection error: {str(conn_error)}")
                    else:
                        logger.info(f"✅ Column {column_name} already exists")
        except Exception as table_error:
            logger.error(f"❌ Error checking users table: {str(table_error)}")

        # Проверяем таблицы Yandex
        required_tables = {
            'yandex_assistant_configs': YandexAssistantConfig,
            'yandex_conversations': YandexConversation,
        }

        for table_name, model_class in required_tables.items():
            if not inspector.has_table(table_name):
                logger.info(f"➕ Creating missing table: {table_name}")
                try:
                    model_class.__table__.create(engine)
                    logger.info(f"✅ Successfully created table: {table_name}")
                except Exception as e:
                    logger.error(f"❌ Failed to create table {table_name}: {str(e)}")
            else:
                logger.info(f"✅ Table {table_name} already exists")

        logger.info("✅ Yandex tables and columns setup completed")

    except Exception as e:
        logger.error(f"❌ Error creating Yandex tables: {str(e)}")
        if not settings.PRODUCTION:
            raise


def create_crm_tables():
    """
    Create CRM (Contacts) tables and check missing columns
    """
    try:
        from backend.models.contact import Contact
        from backend.models.base import Base
        from sqlalchemy import text, inspect
        
        logger.info("📇 Creating CRM tables and checking missing columns...")
        
        # Создаем таблицы CRM
        Base.metadata.create_all(engine)
        
        inspector = inspect(engine)
        
        # Проверяем таблицу contacts
        if not inspector.has_table('contacts'):
            logger.info("➕ Creating contacts table...")
            try:
                Contact.__table__.create(engine)
                logger.info("✅ Successfully created contacts table")
            except Exception as e:
                logger.error(f"❌ Failed to create contacts table: {str(e)}")
        else:
            logger.info("✅ Table contacts already exists")
        
        # Проверяем поле contact_id в таблице conversations
        try:
            if inspector.has_table('conversations'):
                columns = inspector.get_columns('conversations')
                existing_columns = {col['name']: col for col in columns}
                
                if 'contact_id' not in existing_columns:
                    logger.info("➕ Adding contact_id column to conversations table...")
                    
                    try:
                        with engine.connect() as conn:
                            trans = conn.begin()
                            try:
                                # Добавляем колонку без FK constraint
                                conn.execute(text("ALTER TABLE conversations ADD COLUMN contact_id UUID"))
                                trans.commit()
                                logger.info("✅ Successfully added contact_id column")
                                
                                # Создаем индекс
                                trans = conn.begin()
                                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_conversations_contact_id ON conversations(contact_id)"))
                                trans.commit()
                                logger.info("✅ Successfully created index on contact_id")
                                
                                # Добавляем FK constraint с NOT VALID (для больших таблиц)
                                trans = conn.begin()
                                conn.execute(text("""
                                    ALTER TABLE conversations 
                                    ADD CONSTRAINT fk_conversations_contact_id 
                                    FOREIGN KEY (contact_id) REFERENCES contacts(id) ON DELETE CASCADE
                                    NOT VALID
                                """))
                                trans.commit()
                                logger.info("✅ Successfully added FK constraint on contact_id")
                                
                            except Exception as e:
                                trans.rollback()
                                if "already exists" not in str(e).lower():
                                    logger.error(f"❌ Failed to add contact_id: {str(e)}")
                    except Exception as conn_error:
                        logger.error(f"❌ Connection error: {str(conn_error)}")
                else:
                    logger.info("✅ Column contact_id already exists in conversations")
        except Exception as table_error:
            logger.error(f"❌ Error checking conversations table: {str(table_error)}")
        
        logger.info("✅ CRM tables and columns setup completed")
        
    except Exception as e:
        logger.error(f"❌ Error creating CRM tables: {str(e)}")
        if not settings.PRODUCTION:
            raise


def check_and_fix_all_missing_columns():
    """
    Comprehensive check and fix for all missing columns across all tables
    """
    try:
        from sqlalchemy import text, inspect
        
        logger.info("🔧 Comprehensive database schema check and fix...")
        
        inspector = inspect(engine)
        
        # Карта всех таблиц и их обязательных колонок
        schema_fixes = {
            'users': {
                'elevenlabs_api_key': 'VARCHAR NULL',
                'gemini_api_key': 'VARCHAR NULL',
                'grok_api_key': 'VARCHAR NULL',  # 🆕 v3.0
                'cartesia_api_key': 'VARCHAR NULL',  # 🆕 v4.0
                'openrouter_api_key': 'VARCHAR(255) NULL',  # 🆕 Cascade
                'yandex_api_key': 'VARCHAR NULL',  # 🆕 Yandex Cloud API key
                'yandex_folder_id': 'VARCHAR(100) NULL',  # 🆕 Yandex Cloud folder ID
                'fish_api_key': 'VARCHAR NULL',  # 🆕 Fish Audio TTS API key
                'email_verified': 'BOOLEAN DEFAULT FALSE NOT NULL',
                # 🆕 Система кредитов оркестратора Voksy AI Agent
                'credits_balance': 'INTEGER DEFAULT 0 NOT NULL',
                'agent_trial_used': 'BOOLEAN DEFAULT FALSE NOT NULL',
                'agent_trial_started_at': 'TIMESTAMP WITH TIME ZONE NULL',
                'agent_subscription_blocked': 'BOOLEAN DEFAULT FALSE NOT NULL',
                # 🆕 Кредиты каскад-ассистентов (LLM gpt-realtime-2.1-mini на серверном ключе)
                'cascade_credits_balance': 'INTEGER DEFAULT 0 NOT NULL',
                'cascade_trial_granted': 'BOOLEAN DEFAULT FALSE NOT NULL',
                # 🆕 Персональный API-ключ Voksy AI (внешние интеграции, Claude Code)
                'api_key_hash': 'VARCHAR(64) NULL',
                'api_key_prefix': 'VARCHAR(20) NULL',
                'api_key_created_at': 'TIMESTAMP WITH TIME ZONE NULL',
            },
            'conversations': {
                'caller_number': 'VARCHAR(50) NULL',
                'contact_id': 'UUID NULL',
            },
            'grok_assistant_configs': {
                'assistant_type': "VARCHAR(20) DEFAULT 'grok' NOT NULL",
                'openrouter_model': 'VARCHAR(150) NULL',
                'tts_provider': 'VARCHAR(30) NULL',
                'tts_voice': 'VARCHAR(100) NULL',
                'tts_lang': "VARCHAR(10) DEFAULT 'ru' NOT NULL",
                'asr_lang': "VARCHAR(10) DEFAULT 'ru' NOT NULL",
                # 🆕 Пауза перед ответом каскад-агента (пресет 300/650/1000 мс)
                'silence_duration_ms': 'INTEGER DEFAULT 300 NULL',
            },
            'assistant_configs': {
                # Поздние колонки, которых нет в старых alembic-миграциях
                # (свежая БД клона: SELECT падал на enable_vision)
                'google_sheet_id': 'VARCHAR NULL',
                'greeting_message': 'VARCHAR NULL',
                'enable_vision': 'BOOLEAN DEFAULT FALSE NOT NULL',
                'is_public': 'BOOLEAN DEFAULT FALSE NOT NULL',
                'total_conversations': 'INTEGER DEFAULT 0 NOT NULL',
                'temperature': 'FLOAT DEFAULT 0.7 NOT NULL',
                'max_tokens': 'INTEGER DEFAULT 1000 NOT NULL',
                'functions': 'JSON NULL',
            },
            'tasks': {
                'caller_id': 'VARCHAR(20) NULL',
                # 🆕 Канал агентской задачи: call (звонок) / telegram (отложенное
                # сообщение с личного Telegram-аккаунта агента)
                'channel': "VARCHAR(20) DEFAULT 'call' NOT NULL",
            },
            'voximplant_phone_numbers': {
                # 🆕 Привязка номера к автономному агенту (PostCall для входящих)
                'agent_config_id': 'UUID NULL',
            },
            'agent_calls': {
                # 🆕 Направление звонка: outbound / inbound (для UI агента)
                'direction': "VARCHAR(20) DEFAULT 'outbound' NOT NULL",
            },
            'subscription_plans': {
                # Добавьте если нужно
            },
            # 🆕 Индивидуальная база знаний ассистента (владелец + ассистент любого провайдера)
            'pinecone_configs': {
                'user_id': 'UUID NULL',
                'owner_type': 'VARCHAR(20) NULL',
                'owner_id': 'VARCHAR(64) NULL',
            },
            # 🆕 Дискриминатор продукта для раздельного учёта кредитов
            # оркестратора ('orchestrator') и каскада ('cascade').
            'credit_transactions': {
                'product': "VARCHAR(20) DEFAULT 'orchestrator' NOT NULL",
            },
            'credit_packages': {
                'product': "VARCHAR(20) DEFAULT 'orchestrator' NOT NULL",
            },
        }
        
        for table_name, required_columns in schema_fixes.items():
            if not inspector.has_table(table_name):
                logger.warning(f"⚠️ Table {table_name} not found, skipping")
                continue
                
            logger.info(f"🔍 Checking table: {table_name}")
            
            columns = inspector.get_columns(table_name)
            existing_columns = {col['name'] for col in columns}
            
            for column_name, column_definition in required_columns.items():
                if column_name not in existing_columns:
                    logger.info(f"➕ Adding missing column {table_name}.{column_name}")
                    
                    try:
                        with engine.connect() as conn:
                            trans = conn.begin()
                            try:
                                conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_definition}"))
                                trans.commit()
                                logger.info(f"✅ Successfully added {table_name}.{column_name}")
                            except Exception as e:
                                trans.rollback()
                                if "already exists" in str(e).lower():
                                    logger.info(f"ℹ️  Column {table_name}.{column_name} already exists")
                                else:
                                    logger.error(f"❌ Failed to add {table_name}.{column_name}: {str(e)}")
                                    
                    except Exception as conn_error:
                        logger.error(f"❌ Connection error adding {table_name}.{column_name}: {str(conn_error)}")
                else:
                    logger.debug(f"✅ Column {table_name}.{column_name} exists")
        
        logger.info("✅ Comprehensive schema check completed")
        
    except Exception as e:
        logger.error(f"❌ Error in comprehensive schema check: {str(e)}")


def create_email_verification_table():
    """
    Create email_verifications table if it doesn't exist
    """
    try:
        from backend.models.email_verification import EmailVerification
        from backend.models.base import Base
        from sqlalchemy import inspect
        
        logger.info("📧 Checking email_verifications table...")
        
        inspector = inspect(engine)
        
        if not inspector.has_table('email_verifications'):
            logger.info("➕ Creating email_verifications table...")
            EmailVerification.__table__.create(engine)
            logger.info("✅ email_verifications table created successfully")
        else:
            logger.info("✅ email_verifications table already exists")
            
    except Exception as e:
        logger.error(f"❌ Error creating email_verifications table: {str(e)}")
        if not settings.PRODUCTION:
            raise


def create_embed_configs_table():
    """
    Create embed_configs table if it doesn't exist
    
    This table stores configurations for embeddable pages.
    """
    try:
        from backend.models.embed_config import EmbedConfig
        from backend.models.base import Base
        from sqlalchemy import inspect, text
        
        logger.info("🎨 Checking embed_configs table...")
        
        inspector = inspect(engine)
        
        if not inspector.has_table('embed_configs'):
            logger.info("➕ Creating embed_configs table...")
            EmbedConfig.__table__.create(engine)
            logger.info("✅ embed_configs table created successfully")
            
            # Создаем функцию генерации кодов и триггер
            logger.info("➕ Creating embed_code generator function and trigger...")
            
            try:
                with engine.connect() as conn:
                    trans = conn.begin()
                    try:
                        # Функция генерации кода
                        conn.execute(text("""
                            CREATE OR REPLACE FUNCTION generate_embed_code() 
                            RETURNS TEXT AS $$
                            DECLARE
                                new_code TEXT;
                                code_exists BOOLEAN;
                            BEGIN
                                LOOP
                                    new_code := 'w_' || substr(md5(random()::text || clock_timestamp()::text), 1, 12);
                                    SELECT EXISTS(SELECT 1 FROM embed_configs WHERE embed_code = new_code) INTO code_exists;
                                    EXIT WHEN NOT code_exists;
                                END LOOP;
                                RETURN new_code;
                            END;
                            $$ LANGUAGE plpgsql;
                        """))
                        
                        # Триггер функция
                        conn.execute(text("""
                            CREATE OR REPLACE FUNCTION set_embed_code() 
                            RETURNS TRIGGER AS $$
                            BEGIN
                                IF NEW.embed_code IS NULL OR NEW.embed_code = '' THEN
                                    NEW.embed_code := generate_embed_code();
                                END IF;
                                RETURN NEW;
                            END;
                            $$ LANGUAGE plpgsql;
                        """))
                        
                        # Триггер
                        conn.execute(text("""
                            DROP TRIGGER IF EXISTS trigger_set_embed_code ON embed_configs;
                        """))
                        
                        conn.execute(text("""
                            CREATE TRIGGER trigger_set_embed_code
                            BEFORE INSERT ON embed_configs
                            FOR EACH ROW
                            EXECUTE FUNCTION set_embed_code();
                        """))
                        
                        trans.commit()
                        logger.info("✅ Embed code generator and trigger created successfully")
                        
                    except Exception as e:
                        trans.rollback()
                        logger.error(f"❌ Failed to create generator/trigger: {str(e)}")
                        
            except Exception as conn_error:
                logger.error(f"❌ Connection error creating functions: {str(conn_error)}")
                
        else:
            logger.info("✅ embed_configs table already exists")
            
    except Exception as e:
        logger.error(f"❌ Error creating embed_configs table: {str(e)}")
        if not settings.PRODUCTION:
            raise

# ============================================================================
# APPLICATION LIFECYCLE EVENTS
# ============================================================================

def seed_credits_data():
    """
    Идемпотентно засеять данные системы кредитов: тариф `agent` и пакеты докупки.
    ТЗ предполагает ручную подготовку БД, но сидинг делает фичу самовосстанавливающейся.
    """
    try:
        from sqlalchemy import text, inspect
        logger.info("🌱 Seeding credits data (agent plan + packages)...")

        inspector = inspect(engine)
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                # Тариф agent (subscription_plans уже существует).
                # ⚠️ Цена (в сомах, KGS) задаётся ТОЛЬКО при первой вставке и далее
                # управляется через БД (UPDATE subscription_plans SET price=...) —
                # сидинг её больше НЕ перезатирает. Сейчас минимальная тестовая цена.
                if inspector.has_table('subscription_plans'):
                    conn.execute(text("""
                        INSERT INTO subscription_plans (id, code, name, price, max_assistants, description, is_active)
                        VALUES (gen_random_uuid(), 'agent', 'Voksy AI Agent', 50, 3, 'AI-оркестратор автономных звонков', TRUE)
                        ON CONFLICT (code) DO UPDATE SET
                            max_assistants = EXCLUDED.max_assistants
                    """))

                # Пакеты докупки кредитов оркестратора
                if inspector.has_table('credit_packages'):
                    conn.execute(text("""
                        INSERT INTO credit_packages (id, code, product, name, credits, price_rub, sort_order, is_active) VALUES
                            (gen_random_uuid(), 'credits_mini', 'orchestrator', 'Mini', 5000, 490, 1, TRUE),
                            (gen_random_uuid(), 'credits_standard', 'orchestrator', 'Standard', 15000, 1290, 2, TRUE),
                            (gen_random_uuid(), 'credits_pro', 'orchestrator', 'Pro', 50000, 3990, 3, TRUE),
                            (gen_random_uuid(), 'credits_business', 'orchestrator', 'Business', 150000, 9990, 4, TRUE),
                            (gen_random_uuid(), 'credits_enterprise', 'orchestrator', 'Enterprise', 500000, 29990, 5, TRUE)
                        ON CONFLICT (code) DO NOTHING
                    """))

                    # 🆕 Пакеты докупки кредитов каскад-ассистентов (product='cascade').
                    # Та же единица кредита (1 кредит = $0.0001 ×2), те же цены.
                    conn.execute(text("""
                        INSERT INTO credit_packages (id, code, product, name, credits, price_rub, sort_order, is_active) VALUES
                            (gen_random_uuid(), 'cascade_mini', 'cascade', 'Mini', 5000, 490, 1, TRUE),
                            (gen_random_uuid(), 'cascade_standard', 'cascade', 'Standard', 15000, 1290, 2, TRUE),
                            (gen_random_uuid(), 'cascade_pro', 'cascade', 'Pro', 50000, 3990, 3, TRUE),
                            (gen_random_uuid(), 'cascade_business', 'cascade', 'Business', 150000, 9990, 4, TRUE),
                            (gen_random_uuid(), 'cascade_enterprise', 'cascade', 'Enterprise', 500000, 29990, 5, TRUE)
                        ON CONFLICT (code) DO NOTHING
                    """))

                trans.commit()
                logger.info("✅ Credits data seeded")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to seed credits data: {e}")
    except Exception as e:
        logger.error(f"❌ seed_credits_data error: {e}")


def backfill_cascade_trial_credits():
    """
    Разовый массовый грант тестовых кредитов каскада (1500) ВСЕМ существующим
    пользователям. Идемпотентно по флагу users.cascade_trial_granted — уже
    начисленным повторно не выдаём. Каждое начисление фиксируется в
    credit_transactions (product='cascade', type='trial_grant').

    Новые пользователи получают грант лениво при первом обращении к балансу
    каскада (CascadeCreditService.grant_trial в /cascade/credits/balance).
    """
    try:
        from sqlalchemy import text, inspect
        inspector = inspect(engine)
        if not inspector.has_table('users') or not inspector.has_table('credit_transactions'):
            return

        user_cols = {c['name'] for c in inspector.get_columns('users')}
        if 'cascade_trial_granted' not in user_cols or 'cascade_credits_balance' not in user_cols:
            logger.warning("⚠️ cascade credit columns not present yet, skip trial backfill")
            return

        with engine.connect() as conn:
            trans = conn.begin()
            try:
                pending = conn.execute(text(
                    "SELECT COUNT(*) FROM users WHERE cascade_trial_granted = FALSE"
                )).scalar() or 0
                if pending == 0:
                    trans.commit()
                    logger.info("✅ Cascade trial backfill: nothing to grant")
                    return

                # 1) Транзакции начисления (balance_after = баланс ПОСЛЕ гранта).
                conn.execute(text("""
                    INSERT INTO credit_transactions
                        (id, user_id, product, type, amount, balance_after, ref_type, notes, created_at)
                    SELECT gen_random_uuid(), id, 'cascade', 'trial_grant', 300,
                           COALESCE(cascade_credits_balance, 0) + 300, 'cascade_trial',
                           'Cascade trial grant: 300 credits (mass backfill)', now()
                    FROM users
                    WHERE cascade_trial_granted = FALSE
                """))
                # 2) Начисляем баланс и ставим флаг.
                conn.execute(text("""
                    UPDATE users
                    SET cascade_credits_balance = COALESCE(cascade_credits_balance, 0) + 300,
                        cascade_trial_granted = TRUE
                    WHERE cascade_trial_granted = FALSE
                """))
                trans.commit()
                logger.info(f"✅ Cascade trial backfill: granted 300 credits to {pending} users")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Cascade trial backfill failed: {e}")
    except Exception as e:
        logger.error(f"❌ backfill_cascade_trial_credits error: {e}")


def ensure_cascade_credit_packages():
    """
    Гарантированно засеять пакеты докупки кредитов каскада (product='cascade').

    Вынесено из seed_credits_data в ОТДЕЛЬНУЮ транзакцию, чтобы вставка cascade-
    пакетов не откатывалась из-за ошибки в неродственных statements общего сидинга.
    Идемпотентно (ON CONFLICT DO NOTHING). Логирует итоговое число cascade-пакетов.
    """
    try:
        from sqlalchemy import text, inspect
        inspector = inspect(engine)
        if not inspector.has_table('credit_packages'):
            logger.warning("⚠️ credit_packages table missing, skip cascade packages seed")
            return

        # Защитно гарантируем колонку product (на случай если schema-fix не отработал).
        cols = {c['name'] for c in inspector.get_columns('credit_packages')}
        with engine.connect() as conn:
            if 'product' not in cols:
                trans = conn.begin()
                try:
                    conn.execute(text(
                        "ALTER TABLE credit_packages ADD COLUMN product VARCHAR(20) "
                        "DEFAULT 'orchestrator' NOT NULL"
                    ))
                    trans.commit()
                    logger.info("➕ Added credit_packages.product column")
                except Exception as e:
                    trans.rollback()
                    logger.info(f"ℹ️ credit_packages.product add skipped: {e}")

            trans = conn.begin()
            try:
                conn.execute(text("""
                    INSERT INTO credit_packages (id, code, product, name, credits, price_rub, sort_order, is_active) VALUES
                        (gen_random_uuid(), 'cascade_mini', 'cascade', 'Mini', 5000, 490, 1, TRUE),
                        (gen_random_uuid(), 'cascade_standard', 'cascade', 'Standard', 15000, 1290, 2, TRUE),
                        (gen_random_uuid(), 'cascade_pro', 'cascade', 'Pro', 50000, 3990, 3, TRUE),
                        (gen_random_uuid(), 'cascade_business', 'cascade', 'Business', 150000, 9990, 4, TRUE),
                        (gen_random_uuid(), 'cascade_enterprise', 'cascade', 'Enterprise', 500000, 29990, 5, TRUE)
                    ON CONFLICT (code) DO NOTHING
                """))
                trans.commit()
                cnt = conn.execute(text(
                    "SELECT COUNT(*) FROM credit_packages WHERE product = 'cascade' AND is_active = TRUE"
                )).scalar() or 0
                logger.info(f"✅ Cascade packages ensured (active cascade packages: {cnt})")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to ensure cascade packages: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_cascade_credit_packages error: {e}")


def ensure_plan_catalog():
    """
    Каталог тарифов (ветка 2511-beauty): колонки subscription_plans (product, limits, features, …)
    и Beauty-тарифы по умолчанию — services/plan_catalog.ensure_schema. Самым первым делом в каждом
    воркере: связь User.subscription_plan_rel читает эти колонки при любом запросе с тарифом.
    """
    try:
        from backend.services.plan_catalog import ensure_schema
        ensure_schema(engine)
    except Exception as e:
        logger.error(f"❌ ensure_plan_catalog error: {e}")


def ensure_plan_prices():
    """
    Переносит цены платных тарифов из SUBSCRIPTION_PLANS_CONFIG (backend/api/payments.py)
    в subscription_plans при каждом старте. Конфиг — единый источник цен: раньше в БД
    оседали тестовые 10/20/30 сом, и оплата выставляла именно их. Меняет только price
    уже существующих строк; новые строки создаёт платёжный эндпоинт. Идемпотентно.
    """
    try:
        from sqlalchemy import text, inspect
        from backend.api.payments import SUBSCRIPTION_PLANS_CONFIG
        if not inspect(engine).has_table('subscription_plans'):
            return
        with engine.begin() as conn:
            for code, cfg in SUBSCRIPTION_PLANS_CONFIG.items():
                price = float(cfg["base_price"])
                res = conn.execute(
                    text("UPDATE subscription_plans SET price = :price WHERE code = :code AND price <> :price"),
                    {"price": price, "code": code},
                )
                if res.rowcount:
                    logger.info(f"💰 Plan price synced: {code} -> {price:.0f} KGS")
    except Exception as e:
        logger.error(f"❌ ensure_plan_prices error: {e}")


def normalize_agent_contact_stages():
    """
    Разовая нормализация стадий воронки агентских контактов.

    Статус "calling" больше не является стадией контакта (факт «идёт звонок»
    хранится в AgentCall/Task). Старые записи, застрявшие в "calling" из-за
    прежней логики, переводим в "active" ("В работе"), чтобы они корректно
    отображались в канбане воронки.
    """
    try:
        from sqlalchemy import text, inspect

        inspector = inspect(engine)
        if not inspector.has_table('agent_contacts'):
            return

        with engine.connect() as conn:
            trans = conn.begin()
            try:
                result = conn.execute(text(
                    "UPDATE agent_contacts SET status = 'active' WHERE status = 'calling'"
                ))
                trans.commit()
                if result.rowcount:
                    logger.info(f"✅ Normalized {result.rowcount} agent contacts: calling → active")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to normalize agent contact stages: {e}")
    except Exception as e:
        logger.error(f"❌ normalize_agent_contact_stages error: {e}")


def ensure_agent_voice_instructions_column():
    """
    Идемпотентно добавляет колонку voice_additional_instructions в agent_configs.

    Дублирует alembic-миграцию add_voice_instructions на случай, если миграции
    не применились (в продакшене ошибки alembic проглатываются).
    """
    try:
        from sqlalchemy import text, inspect

        inspector = inspect(engine)
        if not inspector.has_table('agent_configs'):
            return

        existing = {c['name'] for c in inspector.get_columns('agent_configs')}
        if 'voice_additional_instructions' in existing:
            return

        with engine.connect() as conn:
            trans = conn.begin()
            try:
                conn.execute(text(
                    "ALTER TABLE agent_configs "
                    "ADD COLUMN IF NOT EXISTS voice_additional_instructions TEXT"
                ))
                trans.commit()
                logger.info("✅ Added column agent_configs.voice_additional_instructions")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to add voice_additional_instructions column: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_voice_instructions_column error: {e}")


def ensure_agent_cascade_voice_columns():
    """
    Идемпотентно добавляет FK-колонки каскад-голоса:
      • agent_configs.cascade_assistant_id  → grok_assistant_configs
      • tasks.cascade_assistant_id          → grok_assistant_configs
    Позволяет автономному агенту использовать каскад как голосовой провайдер.
    """
    try:
        from sqlalchemy import text, inspect
        inspector = inspect(engine)
        stmts = []
        if inspector.has_table('agent_configs'):
            cols = {c['name'] for c in inspector.get_columns('agent_configs')}
            if 'cascade_assistant_id' not in cols:
                stmts.append(
                    "ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS "
                    "cascade_assistant_id UUID REFERENCES grok_assistant_configs(id) ON DELETE SET NULL"
                )
        if inspector.has_table('tasks'):
            cols = {c['name'] for c in inspector.get_columns('tasks')}
            if 'cascade_assistant_id' not in cols:
                stmts.append(
                    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS "
                    "cascade_assistant_id UUID REFERENCES grok_assistant_configs(id)"
                )
        if not stmts:
            return
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                for s in stmts:
                    conn.execute(text(s))
                trans.commit()
                logger.info(f"✅ Added cascade voice FK columns ({len(stmts)})")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to add cascade voice FK columns: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_cascade_voice_columns error: {e}")


def ensure_agent_fish_voice_columns():
    """
    Идемпотентно добавляет FK-колонки fish-голоса:
      • agent_configs.fish_assistant_id  → fish_assistant_configs
      • tasks.fish_assistant_id          → fish_assistant_configs
    Позволяет агенту обзвона использовать Fish Audio как голосовой провайдер.
    """
    try:
        from sqlalchemy import text, inspect
        inspector = inspect(engine)
        if not inspector.has_table('fish_assistant_configs'):
            return
        stmts = []
        if inspector.has_table('agent_configs'):
            cols = {c['name'] for c in inspector.get_columns('agent_configs')}
            if 'fish_assistant_id' not in cols:
                stmts.append(
                    "ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS "
                    "fish_assistant_id UUID REFERENCES fish_assistant_configs(id) ON DELETE SET NULL"
                )
        if inspector.has_table('tasks'):
            cols = {c['name'] for c in inspector.get_columns('tasks')}
            if 'fish_assistant_id' not in cols:
                stmts.append(
                    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS "
                    "fish_assistant_id UUID REFERENCES fish_assistant_configs(id) ON DELETE SET NULL"
                )
        if not stmts:
            return
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                for s in stmts:
                    conn.execute(text(s))
                trans.commit()
                logger.info(f"✅ Added fish voice FK columns ({len(stmts)})")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to add fish voice FK columns: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_fish_voice_columns error: {e}")


def ensure_agent_eleven_voice_columns():
    """
    Идемпотентно добавляет FK-колонки eleven-голоса:
      • agent_configs.eleven_assistant_id  → eleven_assistant_configs
      • tasks.eleven_assistant_id          → eleven_assistant_configs
    Позволяет агенту обзвона использовать ElevenLabs как голосовой провайдер.
    """
    try:
        from sqlalchemy import text, inspect
        inspector = inspect(engine)
        if not inspector.has_table('eleven_assistant_configs'):
            return
        stmts = []
        if inspector.has_table('agent_configs'):
            cols = {c['name'] for c in inspector.get_columns('agent_configs')}
            if 'eleven_assistant_id' not in cols:
                stmts.append(
                    "ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS "
                    "eleven_assistant_id UUID REFERENCES eleven_assistant_configs(id) ON DELETE SET NULL"
                )
        if inspector.has_table('tasks'):
            cols = {c['name'] for c in inspector.get_columns('tasks')}
            if 'eleven_assistant_id' not in cols:
                stmts.append(
                    "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS "
                    "eleven_assistant_id UUID REFERENCES eleven_assistant_configs(id) ON DELETE SET NULL"
                )
        if not stmts:
            return
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                for s in stmts:
                    conn.execute(text(s))
                trans.commit()
                logger.info(f"✅ Added eleven voice FK columns ({len(stmts)})")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to add eleven voice FK columns: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_eleven_voice_columns error: {e}")


def ensure_eleven_voice_engine_columns():
    """
    Движок голоса карточки (ветка 0910-gptlive): eleven_assistant_configs.voice_engine
    (eleven | gpt_live) и live_voice. ORM выбирает эти колонки в КАЖДОМ запросе к
    карточкам, поэтому шаг выполняется в начале старта, до блокировки миграций и в
    каждом воркере: в конце длинной цепочки он не успевал (или не доходил после
    упавшего шага), и список ассистентов / assistants-usage отдавали 500.
    """
    try:
        from sqlalchemy import text, inspect
        inspector = inspect(engine)
        if not inspector.has_table('eleven_assistant_configs'):
            return
        cols = {c['name'] for c in inspector.get_columns('eleven_assistant_configs')}
        stmts = []
        if 'voice_engine' not in cols:
            stmts.append(
                "ALTER TABLE eleven_assistant_configs ADD COLUMN IF NOT EXISTS "
                "voice_engine VARCHAR(20) NOT NULL DEFAULT 'eleven'"
            )
        if 'live_voice' not in cols:
            stmts.append("ALTER TABLE eleven_assistant_configs ADD COLUMN IF NOT EXISTS live_voice VARCHAR(50)")
        if not stmts:
            return
        with engine.begin() as conn:
            for s in stmts:
                conn.execute(text(s))
        logger.info(f"✅ Added eleven voice engine columns ({len(stmts)})")
    except Exception as e:
        logger.error(f"❌ ensure_eleven_voice_engine_columns error: {e}")


def ensure_wallet_columns():
    """
    Кошелёк в сомах: users.wallet_balance (тыйын) / wallet_bonus_granted и таблица
    wallet_transactions. Колонки users ORM выбирает в каждом запросе к пользователю
    (в т.ч. в авторизации), поэтому шаг идёт в начале старта, в каждом воркере.
    """
    try:
        from sqlalchemy import text, inspect
        from backend.models.base import Base
        from backend.models.wallet_transaction import WalletTransaction
        inspector = inspect(engine)
        if not inspector.has_table('users'):
            return
        cols = {c['name'] for c in inspector.get_columns('users')}
        stmts = []
        if 'wallet_balance' not in cols:
            stmts.append("ALTER TABLE users ADD COLUMN IF NOT EXISTS wallet_balance INTEGER NOT NULL DEFAULT 0")
        if 'wallet_bonus_granted' not in cols:
            stmts.append("ALTER TABLE users ADD COLUMN IF NOT EXISTS wallet_bonus_granted BOOLEAN NOT NULL DEFAULT FALSE")
        if stmts:
            with engine.begin() as conn:
                for s in stmts:
                    conn.execute(text(s))
            logger.info(f"✅ Added wallet columns to users ({len(stmts)})")
        if not inspector.has_table('wallet_transactions'):
            Base.metadata.create_all(engine, tables=[WalletTransaction.__table__], checkfirst=True)
            logger.info("✅ Created wallet_transactions")
    except Exception as e:
        logger.error(f"❌ ensure_wallet_columns error: {e}")


def ensure_user_profile_columns():
    """
    Профиль бизнеса и админка «Клиенты» (ветка 1811-niche-admin-speed): users.phone,
    business_niche, business_niche_other, onboarded_at, admin_status, admin_note,
    admin_next_contact_at, signup_notified_at и таблица admin_audit_log (вход в кабинет
    клиента, заметки, статусы), agent_configs.niche_key (какая ниша применена к агенту).
    Колонки users ORM выбирает в каждом запросе с авторизацией, поэтому шаг идёт в самом
    начале старта, в каждом воркере. Идемпотентно.
    """
    try:
        from sqlalchemy import text, inspect
        from backend.models.base import Base
        from backend.models.admin_audit import AdminAuditLog
        inspector = inspect(engine)
        if not inspector.has_table('users'):
            return
        cols = {c['name'] for c in inspector.get_columns('users')}
        wanted = [
            ("phone", "VARCHAR(32)"),
            ("business_niche", "VARCHAR(40)"),
            ("business_niche_other", "VARCHAR(120)"),
            ("onboarded_at", "TIMESTAMPTZ"),
            ("business_profile", "JSONB"),
            ("admin_status", "VARCHAR(20)"),
            ("admin_note", "TEXT"),
            ("admin_next_contact_at", "TIMESTAMPTZ"),
            ("signup_notified_at", "TIMESTAMPTZ"),
        ]
        stmts = [f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {name} {ddl}" for name, ddl in wanted if name not in cols]
        if 'phone' not in cols:
            stmts.append("CREATE INDEX IF NOT EXISTS ix_users_phone ON users (phone)")
        if 'business_niche' not in cols:
            stmts.append("CREATE INDEX IF NOT EXISTS ix_users_business_niche ON users (business_niche)")
        if 'admin_status' not in cols:
            stmts.append("CREATE INDEX IF NOT EXISTS ix_users_admin_status ON users (admin_status)")
        if inspector.has_table('agent_contacts'):
            # карточка клиента (Voksy Beauty, шаг 2.1): ДР, пол, источник. ORM выбирает все колонки
            # AgentContact в каждом запросе к клиентам — поэтому здесь, в самом начале старта
            ccols = {c['name'] for c in inspector.get_columns('agent_contacts')}
            for name, ddl in (("birthday", "DATE"), ("gender", "VARCHAR(1)"), ("source", "VARCHAR(24)"),
                              ("marketing_opt_out_at", "TIMESTAMP")):     # шаг 2.2: клиент отказался от рассылок
                if name not in ccols:
                    stmts.append(f"ALTER TABLE agent_contacts ADD COLUMN IF NOT EXISTS {name} {ddl}")
            if 'source' not in ccols:
                stmts.append("CREATE INDEX IF NOT EXISTS ix_agent_contacts_user_source ON agent_contacts (user_id, source)")
                # досчёт источника старых карточек (salon_clients.backfill_sources) идёт по этому частичному индексу
                stmts.append("CREATE INDEX IF NOT EXISTS ix_agent_contacts_nosource ON agent_contacts (created_at) "
                             "WHERE source IS NULL")
        if inspector.has_table('agent_configs'):
            acols = {c['name'] for c in inspector.get_columns('agent_configs')}
            if 'niche_key' not in acols:
                stmts.append("ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS niche_key VARCHAR(40)")
        if inspector.has_table('agent_knowledge_entries'):
            kcols = {c['name'] for c in inspector.get_columns('agent_knowledge_entries')}
            if 'duration_min' not in kcols:
                stmts.append("ALTER TABLE agent_knowledge_entries ADD COLUMN IF NOT EXISTS duration_min INTEGER")
            # услуги салона (Voksy Beauty, шаг 1.3): цена «до», подготовка, перерыв после, онлайн, предоплата
            for name, ddl in (("price_to", "DOUBLE PRECISION"), ("prep_min", "INTEGER"), ("after_min", "INTEGER"),
                              ("online_booking", "BOOLEAN"), ("prepay", "JSONB"), ("room_ids", "JSONB"),
                              ("repeat_days", "INTEGER")):     # шаг 1.6б: «повторять через N дней»
                if name not in kcols:
                    stmts.append(f"ALTER TABLE agent_knowledge_entries ADD COLUMN IF NOT EXISTS {name} {ddl}")
        if stmts:
            with engine.begin() as conn:
                conn.execute(text("SET LOCAL lock_timeout = '15s'"))
                for s in stmts:
                    conn.execute(text(s))
            logger.info(f"✅ ensure_user_profile_columns: {len(stmts)} statements")
        if not inspector.has_table('admin_audit_log'):
            Base.metadata.create_all(engine, tables=[AdminAuditLog.__table__], checkfirst=True)
            logger.info("✅ Created admin_audit_log")
    except Exception as e:
        logger.error(f"❌ ensure_user_profile_columns error: {e}")


def ensure_booking_tables():
    """
    Онлайн-запись (ветка 1811-niche-admin-speed): booking_resources, bookings, booking_pages.
    Новые таблицы — create_all с checkfirst; идёт в начале старта в каждом воркере.
    """
    try:
        from sqlalchemy import inspect
        from backend.models.base import Base as ModelsBase
        from backend.models.booking import (BookingResource, Booking, BookingPage, SalonMedia, BookingBlock, BookingRoom,
                                            BookingConfirmation)
        from backend.models.salon_manager import ManagerAction, OwnerReport, PushSubscription, WebPushKey
        from backend.models.webchat import WebChatSession, AgentWebChatMessage
        from backend.models.activity import ActivityLog
        from backend.models.automation import NotificationQueue, AutomationRule
        from backend.models.review import SalonReview
        from backend.models.waitlist import WaitlistEntry
        from backend.models.cashbox import CashShift, CashReceipt, CashPayment
        from backend.models.payroll import MasterShift, PayrollAdjustment, PayrollPayout
        existing = set(inspect(engine).get_table_names())
        if not {"users", "agent_contacts", "agent_knowledge_entries"} <= existing:
            return  # пустая база: таблицы создаст общий create_all
        ModelsBase.metadata.create_all(
            bind=engine, tables=[BookingResource.__table__, Booking.__table__, BookingPage.__table__,
                                 SalonMedia.__table__, BookingBlock.__table__, BookingRoom.__table__,
                                 BookingConfirmation.__table__, ManagerAction.__table__, OwnerReport.__table__,
                                 PushSubscription.__table__, WebPushKey.__table__,
                                 WebChatSession.__table__, AgentWebChatMessage.__table__,
                                 ActivityLog.__table__, NotificationQueue.__table__, AutomationRule.__table__,
                                 WaitlistEntry.__table__, CashShift.__table__, CashReceipt.__table__,
                                 CashPayment.__table__, MasterShift.__table__, PayrollAdjustment.__table__,
                                 PayrollPayout.__table__],
            checkfirst=True)
        with engine.begin() as conn:   # 01.12.2026: push на телефон сотрудника (мастер видит свои новые записи)
            from sqlalchemy import text as _t
            # ALTER — только если колонки нет (исключительная блокировка), и ждать не дольше 5 с
            if not conn.execute(_t("SELECT 1 FROM information_schema.columns WHERE table_name = 'push_subscriptions' "
                                   "AND column_name = 'team_member_id'")).first():
                conn.execute(_t("SET LOCAL lock_timeout = '5s'"))
                conn.execute(_t("ALTER TABLE push_subscriptions ADD COLUMN IF NOT EXISTS team_member_id UUID"))
                conn.execute(_t("CREATE INDEX IF NOT EXISTS ix_push_subscriptions_team_member_id "
                                "ON push_subscriptions (team_member_id)"))
        ensure_master_card_columns()
        ensure_booking_guard()
        _review_switch_once()
        if "salon_reviews" not in existing:
            ModelsBase.metadata.create_all(bind=engine, tables=[SalonReview.__table__], checkfirst=True)
            ensure_reviews_backfill()
    except Exception as e:
        logger.error(f"❌ ensure_booking_tables: {e}")


def _review_switch_once() -> None:
    """03.12.2026: просьба оценить визит — только переключатель «Спасибо после визита» в «Автоматизациях».
    Раньше её включал ещё и сценарий ИИ-управляющего «Повтор услуги и отзыв» — мимо выключенного «спасибо».
    Один раз (метка в voksy_data_fixes): у кого этот сценарий включён, а «Спасибо после визита» владелец на
    странице «Автоматизации» не трогал (строки нет или enabled IS NULL), — «спасибо» с оценкой включается, чтобы
    отзывы у них не пропали молча. Кто сам выключил «спасибо» — остаётся выключенным."""
    from sqlalchemy import text as _t
    try:
        with engine.begin() as conn:
            conn.execute(_t("SET LOCAL lock_timeout = '15s'"))
            conn.execute(_t("CREATE TABLE IF NOT EXISTS voksy_data_fixes (key VARCHAR(64) PRIMARY KEY, "
                            "done_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
            if conn.execute(_t("INSERT INTO voksy_data_fixes (key) VALUES ('0312_review_switch') "
                               "ON CONFLICT (key) DO NOTHING RETURNING key")).first() is None:
                return
            # настройки ИИ-управляющего — у первого агента владельца (как в salon_manager)
            users = [r[0] for r in conn.execute(_t("""
                SELECT f.user_id FROM (SELECT DISTINCT ON (a.user_id) a.user_id, a.manager_settings
                                       FROM agent_configs a ORDER BY a.user_id, a.created_at) f
                WHERE COALESCE(f.manager_settings -> 'repeat_review' ->> 'on', 'false') = 'true'
            """)).fetchall()]
            n = 0
            for uid in users:
                row = conn.execute(_t("SELECT enabled FROM automation_rules WHERE user_id = :u AND key = 'thanks'"),
                                   {"u": uid}).first()
                if row is not None and row[0] is False:
                    continue          # владелец сам выключил «Спасибо после визита»
                n += conn.execute(_t("""
                    INSERT INTO automation_rules (id, user_id, key, enabled, params, updated_at)
                    VALUES (gen_random_uuid(), :u, 'thanks', TRUE, CAST('{"ask_review": true}' AS JSONB), now())
                    ON CONFLICT (user_id, key) DO UPDATE SET enabled = TRUE,
                        params = COALESCE(automation_rules.params, '{}'::jsonb) || '{"ask_review": true}'::jsonb,
                        updated_at = now()
                """), {"u": uid}).rowcount
        if n:
            logger.info(f"✅ «Спасибо после визита» с оценкой включено у {n} салонов (была оценка через ИИ-управляющего)")
    except Exception as e:
        logger.error(f"❌ review switch migration: {e}")


def ensure_reviews_backfill():
    """Отзывы (шаг 2.3): оценки, собранные до таблицы salon_reviews (bookings.review_score), переносятся
    туда один раз — по тем же правилам публикации (4–5 — на странице, 1–3 — ждут проверки владельца)."""
    from backend.services import reviews_service
    try:
        with engine.begin() as conn:
            from sqlalchemy import text as _text
            conn.execute(_text("SELECT pg_advisory_xact_lock(26112023)"))
            n = reviews_service.backfill_from_bookings(conn)
        if n:
            logger.info(f"✅ salon_reviews: перенесено оценок из записей: {n}")
    except Exception as e:
        logger.warning(f"⚠️ salon_reviews backfill: {e}")


# Карточка мастера (Voksy Beauty, шаг 1.2): колонки booking_resources, которых нет у старых баз.
MASTER_CARD_COLUMNS = (
    ("pay_percent", "DOUBLE PRECISION"),
    ("pay_fixed", "DOUBLE PRECISION"),
    ("photo_id", "UUID"),
    ("bio", "TEXT"),
    ("experience_since", "INTEGER"),
    ("portfolio", "JSONB"),
    ("certificates", "JSONB"),
    ("service_prices", "JSONB"),
    ("team_member_id", "UUID"),
    ("online_booking", "BOOLEAN NOT NULL DEFAULT TRUE"),
    ("pay_categories", "JSONB"),          # шаг 3.3: свой % по категориям услуг
    ("pay_shift", "DOUBLE PRECISION"),    # шаг 3.3: ставка за выход
)


# Услуги салона (шаг 1.3): подготовка/перерыв и предоплата записи
BOOKING_SERVICE_COLUMNS = (
    ("prep_min", "INTEGER"),
    ("after_min", "INTEGER"),
    ("prepay_amount", "DOUBLE PRECISION"),
    ("prepaid_at", "TIMESTAMP WITH TIME ZONE"),
    ("room_id", "UUID"),          # шаг 1.4: кабинет / кресло
    ("visit_id", "UUID"),         # шаг 1.4: несколько услуг подряд
    ("review_asked_at", "TIMESTAMP WITH TIME ZONE"),   # шаг 1.6б: попросили оценку
    ("review_score", "INTEGER"),                       # оценка клиента 1–5
    ("review_text", "TEXT"),
    ("review_at", "TIMESTAMP WITH TIME ZONE"),
    ("debt_off", "JSONB"),                             # шаг 3.2: долг списан владельцем
)


def ensure_booking_guard():
    """
    Журнал v2 (шаг 1.4): защита от двойной записи в самой базе. Даже если бот, администратор и клиент
    по ссылке нажмут в одну секунду, у мастера (и у кабинета) не окажется двух активных записей на одно
    время: ограничение EXCLUDE USING gist по (мастер, tstzrange(начало, конец)) для активных статусов.
    Первый рубеж — блокировка строки мастера в booking_service (она же учитывает перерывы); это —
    последний. Нужен btree_gist (на PostgreSQL 13+ его может включить владелец базы). Если расширения
    нет или в старых данных уже есть пересечения — пишем в лог и работаем без ограничения.
    """
    from sqlalchemy import text as _text
    for name, col in (("bookings_no_overlap_master", "resource_id"), ("bookings_no_overlap_room", "room_id")):
        try:
            with engine.begin() as conn:
                conn.execute(_text("SELECT pg_advisory_xact_lock(25112028)"))
                exists = conn.execute(_text("SELECT 1 FROM pg_constraint WHERE conname = :n"), {"n": name}).first()
                if exists:
                    continue
                conn.execute(_text("CREATE EXTENSION IF NOT EXISTS btree_gist"))
                conn.execute(_text(
                    f"ALTER TABLE bookings ADD CONSTRAINT {name} EXCLUDE USING gist "
                    f"({col} WITH =, tstzrange(start_at, end_at) WITH &&) "
                    f"WHERE ({col} IS NOT NULL AND status IN ('booked', 'confirmed', 'arrived', 'completed'))"))
            logger.info(f"✅ bookings: защита от двойной записи в базе ({name})")
        except Exception as e:
            logger.warning(f"⚠️ bookings: ограничение {name} не добавлено — защита только блокировкой: {e}")


def ensure_master_card_columns():
    """Колонки карточки мастера и записи — до первого запроса к booking_resources / bookings (ORM
    выбирает все колонки модели). Под advisory-блокировкой: четыре воркера стартуют одновременно."""
    from sqlalchemy import inspect, text as _text
    insp = inspect(engine)
    cols = {c["name"] for c in insp.get_columns("booking_resources")}
    missing = [(n, t) for n, t in MASTER_CARD_COLUMNS if n not in cols]
    bcols = {c["name"] for c in insp.get_columns("bookings")}
    bmissing = [(n, t) for n, t in BOOKING_SERVICE_COLUMNS if n not in bcols]
    pcols = {c["name"] for c in insp.get_columns("booking_pages")}
    if not missing and not bmissing and {"profile", "cash_settings"} <= pcols:
        return
    with engine.begin() as conn:
        conn.execute(_text("SELECT pg_advisory_xact_lock(25112027)"))
        conn.execute(_text("ALTER TABLE booking_pages ADD COLUMN IF NOT EXISTS profile JSONB"))   # страница салона (1.5)
        conn.execute(_text("ALTER TABLE booking_pages ADD COLUMN IF NOT EXISTS cash_settings JSONB"))   # отчёт дня (3.2)
        for name, ddl in missing:
            conn.execute(_text(f"ALTER TABLE booking_resources ADD COLUMN IF NOT EXISTS {name} {ddl}"))
        for name, ddl in bmissing:
            conn.execute(_text(f"ALTER TABLE bookings ADD COLUMN IF NOT EXISTS {name} {ddl}"))
        conn.execute(_text("CREATE INDEX IF NOT EXISTS ix_booking_resources_team_member_id "
                           "ON booking_resources (team_member_id)"))
        conn.execute(_text("CREATE INDEX IF NOT EXISTS ix_bookings_visit ON bookings (visit_id)"))
        conn.execute(_text("CREATE INDEX IF NOT EXISTS ix_bookings_room_start ON bookings (room_id, start_at)"))
    logger.info(f"✅ запись: добавлены колонки {[n for n, _ in missing] + ['bookings.' + n for n, _ in bmissing]}")


def ensure_live_voice_table():
    """
    Свои голоса GPT-Live по описанию (21.11.2026): таблица live_custom_voices. Голоса создаёт
    scripts/create_live_voice.py, реестр — backend/services/live_voices.py. Идемпотентно, в каждом воркере.
    """
    try:
        from sqlalchemy import inspect
        from backend.models.base import Base as ModelsBase
        from backend.models.live_voice import LiveCustomVoice
        existing = set(inspect(engine).get_table_names())
        if "users" not in existing:
            return  # пустая база: таблицы создаст общий create_all
        if "live_custom_voices" not in existing:
            ModelsBase.metadata.create_all(bind=engine, tables=[LiveCustomVoice.__table__], checkfirst=True)
            logger.info("✅ Created live_custom_voices")
    except Exception as e:
        logger.error(f"❌ ensure_live_voice_table: {e}")


def ensure_gemini_voice_table():
    """
    Голоса библиотеки Gemini 4 Live, открытые владельцам (03.12.2026): таблица gemini_library_voices. Голоса
    выбирает scripts/gemini_voices.py, реестр — backend/services/gemini_voices.py. Идемпотентно, в каждом воркере.
    """
    try:
        from sqlalchemy import inspect
        from backend.models.base import Base as ModelsBase
        from backend.models.gemini_voice import GeminiLibraryVoice
        existing = set(inspect(engine).get_table_names())
        if "users" not in existing:
            return  # пустая база: таблицы создаст общий create_all
        if "gemini_library_voices" not in existing:
            ModelsBase.metadata.create_all(bind=engine, tables=[GeminiLibraryVoice.__table__], checkfirst=True)
            logger.info("✅ Created gemini_library_voices")
        else:
            # характер голоса (стиль общения, 03.12.2026). ADD COLUMN — только если колонки нет: даже с IF NOT EXISTS
            # он берёт исключительную блокировку и за чужой открытой транзакцией вешает старт воркера
            cols = {c["name"] for c in inspect(engine).get_columns("gemini_library_voices")}
            if "style" not in cols:
                from sqlalchemy import text as _text
                with engine.begin() as conn:
                    if engine.dialect.name == "postgresql":
                        conn.execute(_text("SET LOCAL lock_timeout = '5s'"))
                    conn.execute(_text("ALTER TABLE gemini_library_voices ADD COLUMN IF NOT EXISTS style VARCHAR(20)"
                                       if engine.dialect.name == "postgresql"
                                       else "ALTER TABLE gemini_library_voices ADD COLUMN style VARCHAR(20)"))
                logger.info("✅ gemini_library_voices.style added")
    except Exception as e:
        logger.error(f"❌ ensure_gemini_voice_table: {e}")
        return
    # Голоса библиотеки по умолчанию (gemini_voices.SEED_LIBRARY_VOICES): только недостающие строки.
    # Два воркера одновременно — уникальный voice_name не даст дубля, второй просто откатится.
    from backend.db.session import SessionLocal
    db = SessionLocal()
    try:
        from backend.services import gemini_voices
        added = gemini_voices.seed_library(db)
        if added:
            logger.info(f"✅ gemini_library_voices: открыто голосов по умолчанию: {added}")
    except Exception as e:
        db.rollback()
        logger.info(f"gemini_library_voices seed skipped: {e}")
    finally:
        db.close()


def ensure_wa_call_tables():
    """
    Звонки WhatsApp голосового агента (ТЗ docs/tz_whatsapp_calls.md): таблица agent_wa_call_accounts.
    Аддитивно, в начале старта в каждом воркере (create_all с checkfirst); сами звонки — в sip_calls.
    """
    try:
        from sqlalchemy import inspect
        from backend.models.base import Base as ModelsBase
        from backend.models.wa_call import AgentWaCallAccount
        existing = set(inspect(engine).get_table_names())
        if not {"users", "agent_configs"} <= existing:
            return  # пустая база: таблицы создаст общий create_all
        if "agent_wa_call_accounts" not in existing:
            ModelsBase.metadata.create_all(bind=engine, tables=[AgentWaCallAccount.__table__], checkfirst=True)
            logger.info("✅ Created agent_wa_call_accounts")
    except Exception as e:
        logger.error(f"❌ ensure_wa_call_tables: {e}")


def ensure_ig_requests_tables():
    """
    Instagram: авто-принятие «Запросов на переписку» (03.12.2026): таблица agent_ig_requests_accounts.
    Аддитивно, в начале старта в каждом воркере (create_all с checkfirst).
    """
    try:
        from sqlalchemy import inspect
        from backend.models.base import Base as ModelsBase
        from backend.models.ig_requests import AgentIgRequestsAccount
        existing = set(inspect(engine).get_table_names())
        if not {"users", "agent_configs"} <= existing:
            return  # пустая база: таблицы создаст общий create_all
        if "agent_ig_requests_accounts" not in existing:
            ModelsBase.metadata.create_all(bind=engine, tables=[AgentIgRequestsAccount.__table__], checkfirst=True)
            logger.info("✅ Created agent_ig_requests_accounts")
            return
        if engine.dialect.name != "postgresql":
            return
        from sqlalchemy import text as _tx
        # 03.12.2026: «устройство» для повторного входа и число для подтверждения в приложении.
        # ALTER — только когда колонки нет и не дольше 5 с (иначе старт воркера встал бы за чужой транзакцией).
        for col, ddl in (("device_enc", "TEXT"), ("code_number", "VARCHAR(40)")):
            try:
                with engine.begin() as conn:
                    has = conn.execute(_tx("SELECT 1 FROM information_schema.columns WHERE table_name = "
                                           "'agent_ig_requests_accounts' AND column_name = :c"), {"c": col}).first()
                    if not has:
                        conn.execute(_tx("SET LOCAL lock_timeout = '5s'"))
                        conn.execute(_tx(f"ALTER TABLE agent_ig_requests_accounts ADD COLUMN IF NOT EXISTS {col} {ddl}"))
                        logger.info(f"✅ agent_ig_requests_accounts.{col} added")
            except Exception as e:
                logger.error(f"❌ ensure_ig_requests_tables: column {col}: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_ig_requests_tables: {e}")


def ensure_team_tables():
    """
    Сотрудники кабинета (ветка 1811-niche-admin-speed): таблица team_members. Нужна до первого
    запроса с токеном сотрудника — шаг в начале старта, в каждом воркере, идемпотентно.
    """
    try:
        from sqlalchemy import inspect
        from backend.models.base import Base as ModelsBase
        from backend.models.team import TeamMember
        existing = set(inspect(engine).get_table_names())
        if "users" not in existing:
            return  # пустая база: таблицы создаст общий create_all
        from backend.models.team import TeamRole
        if "team_members" not in existing:
            ModelsBase.metadata.create_all(bind=engine, tables=[TeamMember.__table__], checkfirst=True)
            logger.info("✅ Created team_members")
        if "team_roles" not in existing:
            ModelsBase.metadata.create_all(bind=engine, tables=[TeamRole.__table__], checkfirst=True)
        from sqlalchemy import text as _tx
        with engine.begin() as conn:   # 01.12.2026: своя роль сотрудника
            # ALTER берёт исключительную блокировку таблицы даже при IF NOT EXISTS: идём только когда колонки
            # нет, и не ждём дольше 5 с — иначе старт воркера встал бы за чужой открытой транзакцией.
            has = conn.execute(_tx("SELECT 1 FROM information_schema.columns WHERE table_name = 'team_members' "
                                   "AND column_name = 'role_id'")).first()
            if not has:
                conn.execute(_tx("SET LOCAL lock_timeout = '5s'"))
                conn.execute(_tx("ALTER TABLE team_members ADD COLUMN IF NOT EXISTS role_id UUID"))
                conn.execute(_tx("CREATE INDEX IF NOT EXISTS ix_team_members_role_id ON team_members (role_id)"))
        # 01.12.2026: мастер («Свой журнал») — только свой журнал. Раньше его можно было совместить с журналом
        # салона и настройками, и массажист видел чужие записи и правил «Страницу салона». Сочетание теперь
        # запрещено (team_service.check_master_only); уже созданным — привести в порядок (идемпотентно).
        try:
            from backend.services import team_service as _ts
            _ts.fix_mixed_master_permissions(engine)
        except Exception as _e:
            logger.error(f"❌ fix master permissions: {_e}")
        # 01.12.2026: вход мастера, созданный при имени «Мастер 2», так и звался «Мастер 2» после
        # переименования мастера в журнале — на «Сотрудниках» не узнать, кто это. Служебное имя входа
        # берём у привязанного мастера (идемпотентно; новое переименование синхронизирует booking API).
        if "booking_resources" in existing:
            from sqlalchemy import text as _t
            with engine.begin() as conn:
                cols = {r[0] for r in conn.execute(_t(
                    "SELECT column_name FROM information_schema.columns WHERE table_name = 'booking_resources'"))}
                if "team_member_id" in cols:
                    n = conn.execute(_t(
                        "UPDATE team_members tm SET name = left(br.name, 120) FROM booking_resources br "
                        "WHERE br.team_member_id = tm.id AND tm.name ~* '^\\s*(мастер|master|сотрудник|массажист)\\s*[-№#]?\\s*[0-9]*\\s*$' "
                        "AND br.name !~* '^\\s*(мастер|master|сотрудник|массажист)\\s*[-№#]?\\s*[0-9]*\\s*$' "
                        "AND coalesce(btrim(br.name), '') <> ''")).rowcount
                    if n:
                        logger.info(f"✅ team_members: {n} входов мастеров получили имя мастера из журнала")
    except Exception as e:
        logger.error(f"❌ ensure_team_tables: {e}")


def ensure_order_tables():
    """
    Заказы (ветка 1811-niche-admin-speed): таблицы orders и order_settings. Идёт в начале старта в
    каждом воркере, идемпотентно (create_all с checkfirst).
    """
    try:
        from sqlalchemy import inspect
        from backend.models.base import Base as ModelsBase
        from backend.models.order import Order, OrderSettings
        existing = set(inspect(engine).get_table_names())
        if not {"users", "agent_contacts"} <= existing:
            return  # пустая база: таблицы создаст общий create_all
        if not {"orders", "order_settings"} <= existing:
            ModelsBase.metadata.create_all(bind=engine, tables=[Order.__table__, OrderSettings.__table__], checkfirst=True)
            logger.info("✅ Created orders / order_settings")
            return
        # 05.12.2026: оплата заказа по чеку — когда оплачен и что показала проверка чека агентом.
        # ADD COLUMN берёт исключительную блокировку даже при IF NOT EXISTS — только если колонки нет.
        from sqlalchemy import text as _text
        cols = {c["name"] for c in inspect(engine).get_columns("orders")}
        missing = [(n, t) for n, t in (("paid_at", "TIMESTAMPTZ"), ("payment_info", "JSONB")) if n not in cols]
        if missing:
            with engine.begin() as conn:
                conn.execute(_text("SET LOCAL lock_timeout = '5s'"))
                for name, typ in missing:
                    conn.execute(_text(f"ALTER TABLE orders ADD COLUMN IF NOT EXISTS {name} {typ}"))
            logger.info(f"✅ orders: added {', '.join(n for n, _ in missing)}")
    except Exception as e:
        logger.error(f"❌ ensure_order_tables: {e}")


def ensure_finance_tables():
    """
    Доходы и расходы (ветка 1811-niche-admin-speed, 19.11.2026): таблица business_expenses и колонки
    booking_resources.pay_percent / pay_fixed (оплата мастера). В начале старта, в каждом воркере, идемпотентно.
    """
    try:
        from sqlalchemy import inspect, text as _text
        from backend.models.base import Base as ModelsBase
        from backend.models.finance import BusinessExpense
        inspector = inspect(engine)
        existing = set(inspector.get_table_names())
        if "users" not in existing:
            return  # пустая база: таблицы создаст общий create_all
        if "booking_resources" in existing:
            cols = {c["name"] for c in inspector.get_columns("booking_resources")}
            with engine.begin() as conn:
                if "pay_percent" not in cols:
                    conn.execute(_text("ALTER TABLE booking_resources ADD COLUMN IF NOT EXISTS pay_percent DOUBLE PRECISION"))
                if "pay_fixed" not in cols:
                    conn.execute(_text("ALTER TABLE booking_resources ADD COLUMN IF NOT EXISTS pay_fixed DOUBLE PRECISION"))
        if "business_expenses" not in existing and "booking_resources" in existing:
            ModelsBase.metadata.create_all(bind=engine, tables=[BusinessExpense.__table__], checkfirst=True)
            logger.info("✅ Created business_expenses")
    except Exception as e:
        logger.error(f"❌ ensure_finance_tables: {e}")


def ensure_inbox_schema():
    """
    Инбокс (ветка 0411-inbox): колонка tasks.created_by (кто поставил задачу:
    owner / NULL = агент) и таблицы inbox_read_state, inbox_translations,
    inbox_settings. Идёт в начале старта, в каждом воркере: строку tasks ORM
    выбирает планировщик на каждом тике и страница CRM, без колонки всё падает
    с UndefinedColumn (правило после инцидента 11.10). Идемпотентно.
    """
    try:
        from sqlalchemy import text, inspect
        from backend.models.base import Base as ModelsBase
        from backend.models.inbox import InboxReadState, InboxTranslation, InboxSettings
        inspector = inspect(engine)
        existing = set(inspector.get_table_names())
        if "tasks" in existing:
            cols = {c["name"] for c in inspector.get_columns("tasks")}
            if "created_by" not in cols:
                with engine.begin() as conn:
                    conn.execute(text("SET LOCAL lock_timeout = '15s'"))
                    conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS created_by VARCHAR(16)"))
                logger.info("✅ ensure_inbox_schema: tasks.created_by added")
            if "call_route" not in cols:
                with engine.begin() as conn:
                    conn.execute(text("SET LOCAL lock_timeout = '15s'"))
                    conn.execute(text("ALTER TABLE tasks ADD COLUMN IF NOT EXISTS call_route VARCHAR(16)"))
                logger.info("✅ ensure_inbox_schema: tasks.call_route added")
        if not {"users", "agent_contacts"} <= existing:
            return  # пустая база: таблицы создаст общий create_all
        ModelsBase.metadata.create_all(
            bind=engine,
            tables=[InboxReadState.__table__, InboxTranslation.__table__, InboxSettings.__table__],
            checkfirst=True,
        )
    except Exception as e:
        logger.error(f"❌ ensure_inbox_schema: {e}")


def ensure_crm_v2_columns():
    """
    CRM v2 (ветка 2510-crm-v2):
      - теги + поля сделки у AgentContact (цветные пилюли, аналитика выручки);
      - pipeline_stages TEXT (JSON) на agent_configs — настраиваемые стадии
        воронки на каждого агента (NULL = использовать дефолт из
        backend/core/pipeline_stages.py).
    Идёт в начале старта, в каждом воркере — ORM выбирает все эти колонки
    в любом запросе списка клиентов; без них всё падает с UndefinedColumn.
    Каждый ALTER отдельной транзакцией — сбой одного не мешает остальным.
    """
    try:
        from sqlalchemy import text, inspect
        inspector = inspect(engine)
        stmts = []
        if inspector.has_table('agent_contacts'):
            cols = {c['name'] for c in inspector.get_columns('agent_contacts')}
            if 'tags' not in cols:
                stmts.append("ALTER TABLE agent_contacts ADD COLUMN IF NOT EXISTS tags TEXT")
            if 'deal_amount' not in cols:
                stmts.append("ALTER TABLE agent_contacts ADD COLUMN IF NOT EXISTS deal_amount NUMERIC(14, 2)")
            if 'deal_currency' not in cols:
                stmts.append("ALTER TABLE agent_contacts ADD COLUMN IF NOT EXISTS deal_currency VARCHAR(8) DEFAULT 'KGS'")
            if 'next_step_text' not in cols:
                stmts.append("ALTER TABLE agent_contacts ADD COLUMN IF NOT EXISTS next_step_text TEXT")
            if 'next_step_at' not in cols:
                stmts.append("ALTER TABLE agent_contacts ADD COLUMN IF NOT EXISTS next_step_at TIMESTAMP")
            if 'lost_reason' not in cols:
                stmts.append("ALTER TABLE agent_contacts ADD COLUMN IF NOT EXISTS lost_reason TEXT")
        if inspector.has_table('agent_configs'):
            cols_cfg = {c['name'] for c in inspector.get_columns('agent_configs')}
            if 'pipeline_stages' not in cols_cfg:
                stmts.append("ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS pipeline_stages TEXT")
        for s in stmts:
            try:
                with engine.begin() as conn:
                    conn.execute(text(s))
            except Exception as e:
                logger.error(f"❌ ensure_crm_v2_columns stmt failed [{s}]: {e}")
        if stmts:
            logger.info(f"✅ CRM v2 columns ({len(stmts)})")
    except Exception as e:
        logger.error(f"❌ ensure_crm_v2_columns error: {e}")


def ensure_chat_v2_columns():
    """
    Переписка v2 (ветка 1210-chat-v2): пауза агента с клиентом, настройки
    мессенджеров и голосовых сообщений агента. Идёт в начале старта, в каждом воркере (как кошелёк):
    agent_contacts и строки подключений ORM выбирает в каждом запросе страницы
    агента и в поллерах, без колонок всё падает с UndefinedColumn (инцидент 11.10).
    Каждый ALTER — отдельной транзакцией: сбой одного не мешает остальным.
    """
    from sqlalchemy import text, inspect
    stmts = {
        "agent_contacts": [
            "ADD COLUMN IF NOT EXISTS ai_paused_until TIMESTAMP",
            "ADD COLUMN IF NOT EXISTS ai_pause_reason VARCHAR(16)",
            # Второй номер / номер для звонков (ветка 2110-client-memory).
            "ADD COLUMN IF NOT EXISTS alt_phones TEXT",
            "ADD COLUMN IF NOT EXISTS call_phone VARCHAR(50)",
            # Один разбор на клиента за раз (services/contact_lease.py, ветка 1111-clean-system).
            "ADD COLUMN IF NOT EXISTS ai_busy_until TIMESTAMP",
        ],
        "agent_whatsapp_accounts": [
            "ADD COLUMN IF NOT EXISTS owner_pause_minutes INTEGER NOT NULL DEFAULT 30",
            "ADD COLUMN IF NOT EXISTS reply_delay_seconds INTEGER NOT NULL DEFAULT 5",
            "ADD COLUMN IF NOT EXISTS voice_reply_mode VARCHAR(16) NOT NULL DEFAULT 'on_voice'",
        ],
        "agent_telegram_accounts": [
            "ADD COLUMN IF NOT EXISTS qr_url TEXT",
            "ADD COLUMN IF NOT EXISTS qr_expires_at TIMESTAMP",
            "ADD COLUMN IF NOT EXISTS owner_pause_minutes INTEGER NOT NULL DEFAULT 30",
            "ADD COLUMN IF NOT EXISTS reply_delay_seconds INTEGER NOT NULL DEFAULT 5",
            "ADD COLUMN IF NOT EXISTS voice_reply_mode VARCHAR(16) NOT NULL DEFAULT 'on_voice'",
        ],
        "agent_configs": [
            "ADD COLUMN IF NOT EXISTS voice_msg_voice_id VARCHAR(255)",
            "ADD COLUMN IF NOT EXISTS voice_msg_voice_name VARCHAR(255)",
            "ADD COLUMN IF NOT EXISTS voice_msg_language VARCHAR(10)",
            "ADD COLUMN IF NOT EXISTS voice_msg_stability DOUBLE PRECISION",
            "ADD COLUMN IF NOT EXISTS voice_msg_engine VARCHAR(16)",
            "ADD COLUMN IF NOT EXISTS voice_msg_openai_voice VARCHAR(32)",
            "ADD COLUMN IF NOT EXISTS voice_msg_auto_share INTEGER",
            # Оповещения владельцу в Telegram (services/owner_notifications.py)
            "ADD COLUMN IF NOT EXISTS notify_new_lead BOOLEAN NOT NULL DEFAULT TRUE",
            "ADD COLUMN IF NOT EXISTS notify_call_summary BOOLEAN NOT NULL DEFAULT TRUE",
            "ADD COLUMN IF NOT EXISTS notify_daily_digest BOOLEAN NOT NULL DEFAULT TRUE",
            "ADD COLUMN IF NOT EXISTS notify_stock BOOLEAN NOT NULL DEFAULT TRUE",
            "ADD COLUMN IF NOT EXISTS catalog_collections JSONB",
            "ADD COLUMN IF NOT EXISTS catalog_sync JSONB",   # меню по ссылке обновляется само (catalog_sync.py)
            "ADD COLUMN IF NOT EXISTS jobs_ran_on JSONB",
            # Google Таблица агента: заявки и прайс (services/sheets_leads.py)
            "ADD COLUMN IF NOT EXISTS leads_sheet_id VARCHAR(128)",
            "ADD COLUMN IF NOT EXISTS leads_sheet_title VARCHAR(255)",
        ],
        "agent_connectors": [
            "ADD COLUMN IF NOT EXISTS owner_pause_minutes INTEGER NOT NULL DEFAULT 30",
            "ADD COLUMN IF NOT EXISTS last_error VARCHAR(500)",
            "ADD COLUMN IF NOT EXISTS reply_delay_seconds INTEGER NOT NULL DEFAULT 5",
        ],
        "agent_telegram_messages": ["ADD COLUMN IF NOT EXISTS sent_by VARCHAR(16)"],
        "agent_whatsapp_messages": ["ADD COLUMN IF NOT EXISTS sent_by VARCHAR(16)"],
        "agent_instagram_messages": ["ADD COLUMN IF NOT EXISTS sent_by VARCHAR(16)"],
    }
    try:
        inspector = inspect(engine)
        existing = set(inspector.get_table_names())
    except Exception as e:
        logger.error(f"❌ ensure_chat_v2_columns: inspect failed: {e}")
        return
    added = 0
    for table, alters in stmts.items():
        if table not in existing:
            continue  # таблицу создаст create_tables, сразу с колонками
        try:
            cols = {c["name"] for c in inspector.get_columns(table)}
        except Exception:
            cols = set()
        for alter in alters:
            col = alter.split("IF NOT EXISTS ", 1)[1].split()[0]
            if col in cols:
                continue
            try:
                with engine.begin() as conn:
                    conn.execute(text("SET LOCAL lock_timeout = '15s'"))
                    conn.execute(text(f'ALTER TABLE "{table}" {alter}'))
                added += 1
            except Exception as e:
                logger.error(f"❌ ensure_chat_v2_columns: {table}.{col}: {e}")
    if added:
        logger.info(f"✅ ensure_chat_v2_columns: added {added} column(s)")
    _reply_delay_5_once(existing)


def _reply_delay_5_once(existing) -> None:
    """01.12.2026: «Отвечать через» по умолчанию 5 с вместо 15 (владелец: первый ответ клиенту — за ~10 с).
    Один раз (метка в voksy_data_fixes) переводим строки со старым значением по умолчанию 15 на 5; кто
    потом сам выберет 15 — так и останется. Новые строки — DEFAULT 5."""
    from sqlalchemy import text
    try:
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL lock_timeout = '15s'"))
            conn.execute(text("CREATE TABLE IF NOT EXISTS voksy_data_fixes (key VARCHAR(64) PRIMARY KEY, "
                              "done_at TIMESTAMPTZ NOT NULL DEFAULT now())"))
            first = conn.execute(text("INSERT INTO voksy_data_fixes (key) VALUES ('0112_reply_delay_5') "
                                      "ON CONFLICT (key) DO NOTHING RETURNING key")).first()
            if first is None:
                return
            n = 0
            for t in ("agent_whatsapp_accounts", "agent_telegram_accounts", "agent_connectors"):
                if t in existing:
                    conn.execute(text(f'ALTER TABLE "{t}" ALTER COLUMN reply_delay_seconds SET DEFAULT 5'))
                    n += conn.execute(text(f'UPDATE "{t}" SET reply_delay_seconds = 5 WHERE reply_delay_seconds = 15')).rowcount
        logger.info(f"✅ reply_delay_seconds 15 → 5: {n} подключений")
    except Exception as e:
        logger.error(f"❌ reply_delay 5 migration: {e}")


def ensure_knowledge_v2_tables():
    """
    База знаний v2 (ветка 1410-kb-v2): таблицы agent_knowledge_entries и
    agent_knowledge_gaps. Идёт в начале старта, в каждом воркере — знания
    читаются при сборке промпта на КАЖДОМ звонке и сообщении, без таблиц
    падает любой ответ агента (правило после инцидента 11.10).
    create_all с конкретными таблицами идемпотентен: существующие не трогает.
    """
    try:
        from sqlalchemy import inspect
        from backend.models.agent_knowledge import AgentKnowledgeEntry, AgentKnowledgeGap
        from backend.models.base import Base as ModelsBase

        # Совсем новая база: users и agent_configs ещё не созданы, а на них
        # ссылаются внешние ключи знаний. Молча уходим — обе таблицы создаст
        # общий create_all ниже по старту, сразу с правильными ключами.
        # Без этой проверки первый деплой писал в лог красный ERROR
        # «relation "users" does not exist», хотя всё в порядке.
        existing = set(inspect(engine).get_table_names())
        if not {"users", "agent_configs"} <= existing:
            logger.info("ℹ️ ensure_knowledge_v2_tables: база пустая, таблицы создаст create_all")
            return

        ModelsBase.metadata.create_all(
            bind=engine,
            tables=[AgentKnowledgeEntry.__table__, AgentKnowledgeGap.__table__],
            checkfirst=True,
        )
    except Exception as e:
        logger.error(f"❌ ensure_knowledge_v2_tables: {e}")
        return
    # Каталог как у магазина (13.11.2026): колонки позиции. Таблица могла быть создана
    # раньше — create_all колонки не добавляет. Каждый ALTER отдельной транзакцией.
    try:
        from sqlalchemy import text
        cols = {c["name"] for c in inspect(engine).get_columns("agent_knowledge_entries")}
        for col, ddl in (("collection", "VARCHAR(120)"), ("sizes", "JSONB"),
                         ("stock_qty", "INTEGER"), ("old_price", "DOUBLE PRECISION"), ("variants", "JSONB")):
            if col in cols:
                continue
            try:
                with engine.begin() as conn:
                    conn.execute(text("SET LOCAL lock_timeout = '15s'"))
                    conn.execute(text(f'ALTER TABLE "agent_knowledge_entries" ADD COLUMN IF NOT EXISTS {col} {ddl}'))
            except Exception as e:
                logger.error(f"❌ ensure_knowledge_v2_tables: колонка {col}: {e}")
        with engine.begin() as conn:
            conn.execute(text("SET LOCAL lock_timeout = '15s'"))
            conn.execute(text('CREATE INDEX IF NOT EXISTS ix_kb_entries_agent_collection '
                              'ON agent_knowledge_entries (agent_config_id, kind, collection)'))
    except Exception as e:
        logger.error(f"❌ ensure_knowledge_v2_tables: колонки каталога: {e}")
    logger.info("✅ ensure_knowledge_v2_tables: база знаний v2 готова")


def ensure_branding_columns():
    """
    Фирменный стиль документов агента (ветка 1310-kp-design): колонки
    agent_configs.brand_*. Идёт в начале старта, в каждом воркере — строку
    agent_configs ORM выбирает на каждой странице агента и в каждом вызове
    create_document, без колонок всё падает с UndefinedColumn (правило после
    инцидента 11.10). Каждый ALTER — отдельной транзакцией.
    """
    from sqlalchemy import text, inspect
    alters = [
        "ADD COLUMN IF NOT EXISTS brand_company_name VARCHAR(255)",
        "ADD COLUMN IF NOT EXISTS brand_color VARCHAR(16)",
        "ADD COLUMN IF NOT EXISTS brand_contacts VARCHAR(500)",
        "ADD COLUMN IF NOT EXISTS brand_logo_file_id UUID",
        # Окно звонков агента вкл/выкл (ветка 2010-live-human) — та же таблица,
        # тот же ранний старт, поэтому здесь, а не отдельной функцией.
        "ADD COLUMN IF NOT EXISTS call_window_enabled BOOLEAN NOT NULL DEFAULT TRUE",
        # Голосовой режим владельца (ветка 0811-voice-jarvis): обращение и голос
        "ADD COLUMN IF NOT EXISTS owner_voice_prefs JSONB",
        # ИИ-управляющий салона (Voksy Beauty 1.6б): сценарии, автономность, отчёты
        "ADD COLUMN IF NOT EXISTS manager_settings JSONB",
        # Цель звонка (27.11.2026, звонок f9b4a269): к какому результату голосовой агент ведёт клиента;
        # пусто — цель ниши владельца (agent_voice_context.call_goal_block)
        "ADD COLUMN IF NOT EXISTS voice_goal TEXT",
        # Клиент замолчал в переписке N минут → звонок (services/silence_call.py, 30.11.2026); 0/NULL — выкл.
        "ADD COLUMN IF NOT EXISTS silence_call_minutes INTEGER",
        # Агент звонит сам только один раз — клиент замолчал в переписке (services/call_policy.py, 03.12.2026)
        "ADD COLUMN IF NOT EXISTS call_initiative VARCHAR(20)",
        # Интим-намёки: отказ и закрытый чат кодом (services/intimate_guard.py, 03.12.2026)
        "ADD COLUMN IF NOT EXISTS intimate_guard BOOLEAN",
        "ADD COLUMN IF NOT EXISTS forbidden_words TEXT",
        # Антиспам и лимиты (services/chat_limits.py, services/call_limits.py, 03.12.2026): ответов бота
        # одному клиенту за период, длительность звонка (оператор и WhatsApp), входящих от номера в день
        "ADD COLUMN IF NOT EXISTS reply_limit INTEGER",
        "ADD COLUMN IF NOT EXISTS reply_limit_days INTEGER",
        "ADD COLUMN IF NOT EXISTS call_max_minutes INTEGER",
        "ADD COLUMN IF NOT EXISTS wa_call_max_minutes INTEGER",
        "ADD COLUMN IF NOT EXISTS inbound_calls_per_day INTEGER",
    ]
    try:
        inspector = inspect(engine)
        if "agent_configs" not in set(inspector.get_table_names()):
            return  # таблицу создаст create_tables, сразу с колонками
        cols = {c["name"] for c in inspector.get_columns("agent_configs")}
    except Exception as e:
        logger.error(f"❌ ensure_branding_columns: inspect failed: {e}")
        return
    added = 0
    for alter in alters:
        col = alter.split("IF NOT EXISTS ", 1)[1].split()[0]
        if col in cols:
            continue
        try:
            with engine.begin() as conn:
                conn.execute(text("SET LOCAL lock_timeout = '15s'"))
                conn.execute(text(f'ALTER TABLE "agent_configs" {alter}'))
                if col == "call_window_enabled":
                    # Окно звонков теперь берётся из рабочих часов агента. До этого
                    # они нигде не применялись (adjust_to_working_hours — no-op), а
                    # звонки резал жёсткий код 09–20; у всех агентов лежал
                    # неиспользуемый дефолт «до 21». Один раз — только при добавлении
                    # колонки — ставим 20, чтобы поведение не изменилось.
                    conn.execute(text(
                        'UPDATE "agent_configs" SET working_hours_end = 20 WHERE working_hours_end = 21'
                    ))
            added += 1
        except Exception as e:
            logger.error(f"❌ ensure_branding_columns: agent_configs.{col}: {e}")
    if added:
        logger.info(f"✅ ensure_branding_columns: added {added} column(s)")


def ensure_agent_attachment_columns():
    """
    Колонки вложений агента обзвона (ветка 0410-golos): attachment_id в
    agent_telegram_messages / agent_instagram_messages и таблица agent_files.
    Запускается СРАЗУ после create_tables: поллеры Telegram/Instagram пишут в
    эти таблицы с первых секунд, а универсальный ensure_all_model_columns
    стоит в самом конце длинной цепочки (и не выполняется вовсе, если любой
    шаг до него упал) — без этого шага каждое входящее падало на
    «column attachment_id does not exist».
    """
    try:
        from sqlalchemy import text, inspect
        from backend.models.base import Base
        from backend.models.agent_file import AgentFile
        Base.metadata.create_all(engine, tables=[AgentFile.__table__])
        inspector = inspect(engine)
        with engine.begin() as conn:
            for table in ("agent_telegram_messages", "agent_instagram_messages"):
                if inspector.has_table(table):
                    conn.execute(text(f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS attachment_id UUID'))
        logger.info("✅ ensure_agent_attachment_columns: agent_files + attachment_id ready")
    except Exception as e:
        logger.error(f"❌ ensure_agent_attachment_columns error: {e}")


def ensure_task_model_columns():
    """
    Идемпотентно досоздаёт в tasks колонки, появившиеся позже старых
    alembic-миграций. Свежая БД (клон) создаёт tasks по старой схеме, а
    Base.metadata.create_all существующую таблицу не изменяет — планировщик
    падал на несуществующей tasks.cartesia_assistant_id каждые 30 секунд.
    FK-колонки cascade/fish/yandex добавляют свои ensure-шаги — здесь только
    cartesia и агентно-оркестраторные поля.
    """
    try:
        from sqlalchemy import text, inspect
        inspector = inspect(engine)
        if not inspector.has_table('tasks'):
            return
        cols = {c['name'] for c in inspector.get_columns('tasks')}
        defs = []
        if 'cartesia_assistant_id' not in cols and inspector.has_table('cartesia_assistant_configs'):
            defs.append("cartesia_assistant_id UUID REFERENCES cartesia_assistant_configs(id) ON DELETE SET NULL")
        if 'agent_contact_id' not in cols and inspector.has_table('agent_contacts'):
            defs.append("agent_contact_id UUID REFERENCES agent_contacts(id) ON DELETE SET NULL")
        if 'agent_call_id' not in cols and inspector.has_table('agent_calls'):
            defs.append("agent_call_id UUID REFERENCES agent_calls(id) ON DELETE SET NULL")
        if 'is_agent_task' not in cols:
            defs.append("is_agent_task BOOLEAN DEFAULT FALSE NOT NULL")
        if 'pre_call_response_id' not in cols:
            defs.append("pre_call_response_id VARCHAR(255)")
        if 'post_call_decision' not in cols:
            defs.append("post_call_decision VARCHAR(50)")
        if 'retry_count' not in cols:
            defs.append("retry_count INTEGER DEFAULT 0 NOT NULL")
        if 'custom_greeting' not in cols:
            defs.append("custom_greeting TEXT")
        if 'call_session_id' not in cols:
            defs.append("call_session_id VARCHAR(255)")
        if 'call_started_at' not in cols:
            defs.append("call_started_at TIMESTAMP WITH TIME ZONE")
        if 'call_completed_at' not in cols:
            defs.append("call_completed_at TIMESTAMP WITH TIME ZONE")
        if 'call_result' not in cols:
            defs.append("call_result TEXT")

        # Колонки, которые в модели Task nullable, а в старой схеме клона NOT NULL.
        # Главная — contact_id: у задач агента обзвона CRM-контакта нет (только
        # agent_contact_id), и вставка падала NotNullViolation при постановке звонка.
        from backend.models.task import Task as _Task
        nullable_in_model = {c.name for c in _Task.__table__.columns if c.nullable and not c.primary_key}
        relax = [
            c['name'] for c in inspector.get_columns('tasks')
            if c['name'] in nullable_in_model and not c.get('nullable', True)
        ]
        if relax:
            with engine.connect() as conn:
                trans = conn.begin()
                try:
                    for name in relax:
                        conn.execute(text(f'ALTER TABLE tasks ALTER COLUMN "{name}" DROP NOT NULL'))
                    trans.commit()
                    logger.info(f"✅ tasks: dropped NOT NULL on {relax}")
                except Exception as e:
                    trans.rollback()
                    logger.error(f"❌ Failed to drop NOT NULL on tasks {relax}: {e}")

        if not defs:
            return
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                for d in defs:
                    conn.execute(text(f"ALTER TABLE tasks ADD COLUMN IF NOT EXISTS {d}"))
                trans.commit()
                added = [d.split()[0] for d in defs]
                logger.info(f"✅ Added missing tasks columns ({len(defs)}): {added}")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to add missing tasks columns: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_task_model_columns error: {e}")


def ensure_all_model_columns():
    """
    Универсальный доводчик схемы: сравнивает колонки ВСЕХ ORM-моделей с БД
    и добавляет недостающие. Старые alembic-миграции клона создают таблицы
    без поздних колонок, а create_all существующие таблицы не меняет — из-за
    этого SELECT падал на tasks.cartesia_assistant_id, assistant_configs.
    enable_vision, gemini_assistant_configs.model и т.д. (по одной на релиз).

    NOT NULL-колонки добавляются с DEFAULT из модели, если он скалярный;
    иначе колонка добавляется nullable — цель «работает», а не идеальная
    схема. FK-констрейнты здесь не создаются (их добавляют специализированные
    ensure-шаги выше — этот запускается после них и только досоздаёт хвосты).
    """
    try:
        from sqlalchemy import text, inspect
        from backend.models.base import Base

        inspector = inspect(engine)
        added, failed = [], []

        for table in Base.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                continue  # таблицу целиком создаст create_all
            existing = {c['name'] for c in inspector.get_columns(table.name)}
            for col in table.columns:
                if col.name in existing:
                    continue
                try:
                    col_type = col.type.compile(engine.dialect)
                except Exception as e:
                    failed.append(f"{table.name}.{col.name} (type: {e})")
                    continue

                ddl = f'ALTER TABLE "{table.name}" ADD COLUMN IF NOT EXISTS "{col.name}" {col_type}'

                # Скалярный default из модели → в DDL, чтобы можно было NOT NULL
                default_sql = None
                if col.default is not None and getattr(col.default, 'is_scalar', False):
                    arg = col.default.arg
                    if isinstance(arg, bool):
                        default_sql = 'TRUE' if arg else 'FALSE'
                    elif isinstance(arg, (int, float)):
                        default_sql = str(arg)
                    elif isinstance(arg, str):
                        default_sql = "'" + arg.replace("'", "''") + "'"
                if default_sql is not None:
                    ddl += f' DEFAULT {default_sql}'
                    if not col.nullable:
                        ddl += ' NOT NULL'
                # NOT NULL без дефолта не добавляем — на непустой таблице ALTER упадёт

                try:
                    with engine.connect() as conn:
                        trans = conn.begin()
                        try:
                            conn.execute(text(ddl))
                            trans.commit()
                            added.append(f"{table.name}.{col.name}")
                        except Exception:
                            trans.rollback()
                            raise
                except Exception as e:
                    failed.append(f"{table.name}.{col.name} ({e})")

        if added:
            logger.info(f"✅ ensure_all_model_columns: added {len(added)} columns: {added}")
        else:
            logger.info("✅ ensure_all_model_columns: schema already in sync with models")
        if failed:
            logger.error(f"❌ ensure_all_model_columns: failed for {failed}")
    except Exception as e:
        logger.error(f"❌ ensure_all_model_columns error: {e}")


def ensure_schema_constraints_match_models():
    """
    Идемпотентно убирает из БД ограничения, которых нет в ORM-моделях, — то,
    что ensure_all_model_columns не трогает (он только добавляет колонки).
    Старая схема клона/прода строже моделей, и каждый такой хвост всплывал
    отдельной аварией на первой же вставке:
      • NOT NULL на колонке, которая в модели nullable (tasks.contact_id);
      • CHECK, не объявленный в модели (tasks.check_assistant_type не знал про
        eleven_assistant_id — задачи агента с голосом ElevenLabs не создавались);
      • VARCHAR(n) короче, чем String(m)/Text в модели;
      • значения Python-Enum, которых нет в PostgreSQL ENUM-типе.
    Все шаги только ослабляют схему до модели (данные не меняются, таблицы не
    переписываются); каждое изменение — своя транзакция, определение снятого
    CHECK пишется в лог, чтобы его можно было вернуть руками.
    """
    try:
        from sqlalchemy import text, inspect, CheckConstraint, String, Text
        from sqlalchemy import Enum as SAEnum
        from backend.models.base import Base

        if engine.dialect.name != 'postgresql':
            return

        inspector = inspect(engine)
        existing_tables = set(inspector.get_table_names())
        relaxed, dropped, widened, enum_added, failed = [], [], [], [], []

        def _apply(ddl, label, bucket):
            try:
                with engine.begin() as conn:
                    conn.execute(text(ddl))
                bucket.append(label)
            except Exception as e:
                failed.append(f"{label} ({e})")

        native_enums = {}  # имя PG-типа → значения из модели

        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            db_cols = {c['name']: c for c in inspector.get_columns(table.name)}

            for col in table.columns:
                if isinstance(col.type, SAEnum) and col.type.native_enum and col.type.name:
                    native_enums.setdefault(col.type.name, set()).update(col.type.enums)

                db_col = db_cols.get(col.name)
                if db_col is None or col.primary_key:
                    continue
                label = f"{table.name}.{col.name}"

                # 1. NOT NULL в БД, а в модели колонка nullable
                if col.nullable and not db_col.get('nullable', True):
                    _apply(
                        f'ALTER TABLE "{table.name}" ALTER COLUMN "{col.name}" DROP NOT NULL',
                        label, relaxed,
                    )

                # 2. VARCHAR(n) в БД короче, чем в модели (расширение без перезаписи таблицы)
                if isinstance(col.type, String) and not isinstance(col.type, SAEnum):
                    db_len = getattr(db_col['type'], 'length', None)
                    if db_len and type(db_col['type']).__name__.upper() in ('VARCHAR', 'STRING'):
                        if isinstance(col.type, Text):
                            target = 'TEXT'
                        elif col.type.length is None:
                            target = 'VARCHAR'
                        elif col.type.length > db_len:
                            target = f'VARCHAR({col.type.length})'
                        else:
                            target = None
                        if target:
                            _apply(
                                f'ALTER TABLE "{table.name}" ALTER COLUMN "{col.name}" TYPE {target}',
                                f"{label} VARCHAR({db_len})→{target}", widened,
                            )

            # 3. CHECK-ограничения, которых нет в модели
            declared = {
                str(c.name) for c in table.constraints
                if isinstance(c, CheckConstraint) and c.name
            }
            with engine.connect() as conn:
                checks = conn.execute(text(
                    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conrelid = to_regclass(:t) AND contype = 'c'"
                ), {"t": f'"{table.name}"'}).fetchall()
            for name, definition in checks:
                if name in declared:
                    continue
                logger.warning(f"⚠️ Dropping CHECK {table.name}.{name} not declared in models: {definition}")
                _apply(
                    f'ALTER TABLE "{table.name}" DROP CONSTRAINT IF EXISTS "{name}"',
                    f"{table.name}.{name}", dropped,
                )

        # 4. Недостающие значения PostgreSQL ENUM (ADD VALUE — вне транзакции)
        if native_enums:
            with engine.connect() as conn:
                conn = conn.execution_options(isolation_level="AUTOCOMMIT")
                for type_name, values in native_enums.items():
                    rows = conn.execute(text(
                        "SELECT e.enumlabel FROM pg_enum e JOIN pg_type t ON t.oid = e.enumtypid "
                        "WHERE t.typname = :n"
                    ), {"n": type_name}).fetchall()
                    if not rows:
                        continue  # типа нет (или не native) — создаст create_all
                    present = {r[0] for r in rows}
                    for value in sorted(values - present):
                        label = f"{type_name}.{value}"
                        try:
                            literal = value.replace("'", "''")
                            conn.execute(text(f"ALTER TYPE \"{type_name}\" ADD VALUE IF NOT EXISTS '{literal}'"))
                            enum_added.append(label)
                        except Exception as e:
                            failed.append(f"{label} ({e})")

        changes = {
            "dropped NOT NULL": relaxed,
            "dropped CHECK": dropped,
            "widened": widened,
            "enum values added": enum_added,
        }
        done = {k: v for k, v in changes.items() if v}
        if done:
            logger.info(f"✅ ensure_schema_constraints_match_models: {done}")
        else:
            logger.info("✅ ensure_schema_constraints_match_models: constraints already match models")
        if failed:
            logger.error(f"❌ ensure_schema_constraints_match_models: failed for {failed}")
    except Exception as e:
        logger.error(f"❌ ensure_schema_constraints_match_models error: {e}")


def ensure_task_assistant_fk_on_delete():
    """
    Идемпотентно переводит FK `tasks.*_assistant_id` на ON DELETE SET NULL.

    Колонки создавались без ON DELETE, то есть с дефолтным NO ACTION: пока на
    ассистента ссылается хоть одна задача, удалить его нельзя. Из-за этого
    удаление агента падало с ForeignKeyViolation, если у задачи ранее удалили
    контакт (agent_contact_id → NULL) и её переставали находить по контактам.

    Задача без ассистента безвредна: планировщик пропускает такие задачи, а
    удаление агента чистит их явно (см. api/agent.py::delete_agent).
    """
    assistant_columns = {
        "assistant_id", "gemini_assistant_id", "cartesia_assistant_id",
        "yandex_assistant_id", "cascade_assistant_id", "fish_assistant_id",
    }
    try:
        from sqlalchemy import text, inspect
        inspector = inspect(engine)
        if not inspector.has_table('tasks'):
            return

        fixed = 0
        with engine.connect() as conn:
            # Имена constraint'ов читаем из БД, а не угадываем: часть колонок
            # добавлялась разными механизмами и могла получить своё имя.
            for fk in inspector.get_foreign_keys('tasks'):
                columns = fk.get('constrained_columns') or []
                name = fk.get('name')
                target_table = fk.get('referred_table')
                if len(columns) != 1 or columns[0] not in assistant_columns:
                    continue
                if not name or not target_table:
                    continue
                if (fk.get('options') or {}).get('ondelete', '').upper() == 'SET NULL':
                    continue  # уже починен — не берём лишний раз ACCESS EXCLUSIVE

                column = columns[0]
                # DROP и ADD в одной транзакции: если ADD не пройдёт
                # (например, есть висячая ссылка), старый constraint вернётся.
                trans = conn.begin()
                try:
                    conn.execute(text(f'ALTER TABLE tasks DROP CONSTRAINT "{name}"'))
                    conn.execute(text(
                        f'ALTER TABLE tasks ADD CONSTRAINT "{name}" '
                        f'FOREIGN KEY ({column}) REFERENCES {target_table}(id) '
                        f'ON DELETE SET NULL'
                    ))
                    trans.commit()
                    fixed += 1
                except Exception as e:
                    trans.rollback()
                    logger.error(f"❌ Failed to fix FK {name} on tasks.{column}: {e}")

        if fixed:
            logger.info(f"✅ tasks assistant FKs switched to ON DELETE SET NULL ({fixed})")
    except Exception as e:
        logger.error(f"❌ ensure_task_assistant_fk_on_delete error: {e}")


def ensure_agent_knowledge_base_columns():
    """
    Идемпотентно добавляет колонки базы знаний (Pinecone) в agent_configs.

    Дублирует alembic-миграцию add_agent_knowledge_base на случай, если миграции
    не применились (в продакшене ошибки alembic проглатываются).
    """
    try:
        from sqlalchemy import text, inspect

        inspector = inspect(engine)
        if not inspector.has_table('agent_configs'):
            return

        existing = {c['name'] for c in inspector.get_columns('agent_configs')}
        statements = [
            ("kb_namespace", "ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS kb_namespace VARCHAR(64)"),
            ("kb_char_count", "ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS kb_char_count INTEGER NOT NULL DEFAULT 0"),
            ("kb_content", "ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS kb_content TEXT"),
            ("kb_name", "ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS kb_name VARCHAR(100)"),
            ("kb_updated_at", "ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS kb_updated_at TIMESTAMP"),
        ]
        missing = [(col, sql) for col, sql in statements if col not in existing]
        if not missing:
            return

        with engine.connect() as conn:
            trans = conn.begin()
            try:
                for _col, sql in missing:
                    conn.execute(text(sql))
                trans.commit()
                logger.info(f"✅ Added agent_configs knowledge base columns: {[c for c, _ in missing]}")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to add knowledge base columns: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_knowledge_base_columns error: {e}")


def ensure_agent_public_access_columns():
    """
    Идемпотентно добавляет колонки публичного HTTP-канала в agent_configs.

    public_api_key — секретный ключ приёма заявок «сервер-к-серверу»,
    public_enabled — флаг включения канала.
    """
    try:
        from sqlalchemy import text, inspect

        inspector = inspect(engine)
        if not inspector.has_table('agent_configs'):
            return

        existing = {c['name'] for c in inspector.get_columns('agent_configs')}
        statements = [
            ("public_api_key", "ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS public_api_key VARCHAR(64)"),
            ("public_enabled", "ALTER TABLE agent_configs ADD COLUMN IF NOT EXISTS public_enabled BOOLEAN NOT NULL DEFAULT FALSE"),
        ]
        missing = [(col, sql) for col, sql in statements if col not in existing]
        # Уникальный индекс на ключ (после создания колонки)
        index_sql = (
            "CREATE UNIQUE INDEX IF NOT EXISTS ix_agent_configs_public_api_key "
            "ON agent_configs (public_api_key)"
        )

        with engine.connect() as conn:
            trans = conn.begin()
            try:
                for _col, sql in missing:
                    conn.execute(text(sql))
                conn.execute(text(index_sql))
                trans.commit()
                if missing:
                    logger.info(f"✅ Added agent_configs public access columns: {[c for c, _ in missing]}")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to add public access columns: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_public_access_columns error: {e}")


def ensure_payment_finik_columns():
    """
    Идемпотентно добавляет колонки Finik в payment_transactions:
      - finik_transaction_id (уникальный индекс — идемпотентность webhook'ов);
      - payment_url (URL платёжной страницы Finik).
    Существующие записи не меняются (payment_system у них остаётся 'robokassa' —
    историческая маркировка старых платежей).
    """
    try:
        from sqlalchemy import text, inspect

        inspector = inspect(engine)
        if not inspector.has_table('payment_transactions'):
            return

        existing = {c['name'] for c in inspector.get_columns('payment_transactions')}

        with engine.connect() as conn:
            trans = conn.begin()
            try:
                if 'finik_transaction_id' not in existing:
                    conn.execute(text(
                        "ALTER TABLE payment_transactions "
                        "ADD COLUMN IF NOT EXISTS finik_transaction_id VARCHAR(100)"
                    ))
                    logger.info("✅ Added column payment_transactions.finik_transaction_id")
                if 'payment_url' not in existing:
                    conn.execute(text(
                        "ALTER TABLE payment_transactions "
                        "ADD COLUMN IF NOT EXISTS payment_url VARCHAR(1000)"
                    ))
                    logger.info("✅ Added column payment_transactions.payment_url")

                # Уникальный частичный индекс: один Finik transactionId — одно зачисление
                conn.execute(text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_payment_transactions_finik_tx "
                    "ON payment_transactions(finik_transaction_id) "
                    "WHERE finik_transaction_id IS NOT NULL"
                ))

                # Новые платежи по умолчанию — Finik / KGS
                conn.execute(text(
                    "ALTER TABLE payment_transactions "
                    "ALTER COLUMN payment_system SET DEFAULT 'finik'"
                ))
                conn.execute(text(
                    "ALTER TABLE payment_transactions "
                    "ALTER COLUMN currency SET DEFAULT 'KGS'"
                ))

                trans.commit()
                logger.info("✅ payment_transactions: Finik columns/index ensured")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to ensure Finik payment columns: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_payment_finik_columns error: {e}")


def ensure_agent_webhook_columns():
    """
    Идемпотентно добавляет колонку вебхука оркестратора в agent_configs.

    webhook_url — URL, на который оркестратор (чат / PostCall) шлёт событие
    через tool send_webhook. Миграции не используем — добавляем при старте.
    """
    try:
        from sqlalchemy import text, inspect

        inspector = inspect(engine)
        if not inspector.has_table('agent_configs'):
            return

        existing = {c['name'] for c in inspector.get_columns('agent_configs')}
        if 'webhook_url' in existing:
            return

        with engine.connect() as conn:
            trans = conn.begin()
            try:
                conn.execute(text(
                    "ALTER TABLE agent_configs "
                    "ADD COLUMN IF NOT EXISTS webhook_url VARCHAR(500)"
                ))
                trans.commit()
                logger.info("✅ Added column agent_configs.webhook_url")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to add webhook_url column: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_webhook_columns error: {e}")


def ensure_agent_inbound_first_phrase_column():
    """
    Идемпотентно добавляет колонку inbound_first_phrase в agent_configs.

    inbound_first_phrase — первая фраза голосового агента при входящем звонке
    (с опциональной переменной {name}). Миграции не используем — добавляем
    при старте.
    """
    try:
        from sqlalchemy import text, inspect

        inspector = inspect(engine)
        if not inspector.has_table('agent_configs'):
            return

        existing = {c['name'] for c in inspector.get_columns('agent_configs')}
        if 'inbound_first_phrase' in existing:
            return

        with engine.connect() as conn:
            trans = conn.begin()
            try:
                conn.execute(text(
                    "ALTER TABLE agent_configs "
                    "ADD COLUMN IF NOT EXISTS inbound_first_phrase TEXT"
                ))
                trans.commit()
                logger.info("✅ Added column agent_configs.inbound_first_phrase")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to add inbound_first_phrase column: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_inbound_first_phrase_column error: {e}")


def ensure_agent_orchestrator_model_migration():
    """
    Переводит агентов с устаревших слагов моделей на актуальные.

    Слаг google/gemini-3.1-pro на OpenRouter не существует (там только
    -preview), поэтому агент с ним падал при первом же вызове оркестратора,
    а после ужесточения валидации у него ещё и перестали бы сохраняться
    настройки. Карта соответствий — LEGACY_MODEL_ALIASES в services/agent_models.py.

    Идемпотентно: повторный запуск не находит строк и ничего не делает.
    """
    try:
        from sqlalchemy import text, inspect
        from backend.services.agent_models import LEGACY_MODEL_ALIASES

        if not LEGACY_MODEL_ALIASES:
            return

        inspector = inspect(engine)
        if not inspector.has_table('agent_configs'):
            return

        with engine.connect() as conn:
            trans = conn.begin()
            try:
                for old_slug, new_slug in LEGACY_MODEL_ALIASES.items():
                    result = conn.execute(
                        text(
                            "UPDATE agent_configs SET orchestrator_model = :new "
                            "WHERE orchestrator_model = :old"
                        ),
                        {"new": new_slug, "old": old_slug},
                    )
                    if result.rowcount:
                        logger.info(
                            f"✅ Orchestrator model migrated: {old_slug} → {new_slug} "
                            f"({result.rowcount} agents)"
                        )
                trans.commit()
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ Failed to migrate orchestrator models: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_orchestrator_model_migration error: {e}")


def ensure_voice_assistant_fk_rules():
    """
    Идемпотентно приводит правила ON DELETE для FK голосовых ассистентов к SET NULL.

    Прод создаёт схему через create_all, поэтому исторически часть FK получила
    неверное правило удаления:
      - agent_configs.gemini_assistant_id было ON DELETE CASCADE → удаление
        Gemini-ассистента каскадом сносило целого агента;
      - tasks.assistant_id было NO ACTION → блокировало удаление OpenAI-ассистента,
        если на него ссылалась задача.
    Оба случая лечатся переводом правила в SET NULL (как уже сделано у gemini/cartesia
    в tasks и у openai/cartesia в agent_configs). Без этого фикс удаления ассистентов
    «откатится» при пересоздании БД.
    """
    # (table, column, ref_table, drop_constraint_names, target_constraint_name)
    targets = [
        (
            "agent_configs", "gemini_assistant_id", "gemini_assistant_configs",
            ["agent_configs_gemini_assistant_id_fkey", "agent_configs_assistant_id_fkey"],
            "agent_configs_gemini_assistant_id_fkey",
        ),
        (
            "tasks", "assistant_id", "assistant_configs",
            ["tasks_assistant_id_fkey"],
            "tasks_assistant_id_fkey",
        ),
    ]
    try:
        from sqlalchemy import text, inspect

        inspector = inspect(engine)
        for table, column, ref_table, drop_names, target_name in targets:
            if not inspector.has_table(table) or not inspector.has_table(ref_table):
                continue
            try:
                with engine.connect() as conn:
                    # Текущее правило удаления для FK на этой колонке
                    rule = conn.execute(text("""
                        SELECT rc.delete_rule
                        FROM information_schema.table_constraints tc
                        JOIN information_schema.key_column_usage kcu
                             ON tc.constraint_name = kcu.constraint_name
                            AND tc.table_schema = kcu.table_schema
                        JOIN information_schema.referential_constraints rc
                             ON tc.constraint_name = rc.constraint_name
                            AND tc.table_schema = rc.constraint_schema
                        WHERE tc.constraint_type = 'FOREIGN KEY'
                          AND tc.table_name = :table
                          AND kcu.column_name = :column
                        LIMIT 1
                    """), {"table": table, "column": column}).scalar()

                    if rule == "SET NULL":
                        continue  # уже корректно — ничего не делаем

                    trans = conn.begin()
                    try:
                        for name in drop_names:
                            conn.execute(text(
                                f'ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}'
                            ))
                        conn.execute(text(
                            f'ALTER TABLE {table} '
                            f'ADD CONSTRAINT {target_name} '
                            f'FOREIGN KEY ({column}) '
                            f'REFERENCES {ref_table}(id) ON DELETE SET NULL'
                        ))
                        trans.commit()
                        logger.info(
                            f"✅ FK {table}.{column} → {ref_table} "
                            f"set to ON DELETE SET NULL (was {rule})"
                        )
                    except Exception as e:
                        trans.rollback()
                        logger.error(f"❌ Failed to fix FK {table}.{column}: {e}")
            except Exception as e:
                logger.error(f"❌ ensure_voice_assistant_fk_rules({table}.{column}) error: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_voice_assistant_fk_rules error: {e}")


def ensure_yandex_agent_columns():
    """
    Идемпотентно добавляет FK-колонки yandex_assistant_id для поддержки
    Яндекс-ассистентов в качестве голосовых у автономного агента:
      - agent_configs.yandex_assistant_id → yandex_assistant_configs (SET NULL)
      - tasks.yandex_assistant_id → yandex_assistant_configs (SET NULL)
    """
    try:
        from sqlalchemy import text, inspect

        inspector = inspect(engine)
        if not inspector.has_table('yandex_assistant_configs'):
            return

        targets = [
            ("agent_configs", "agent_configs_yandex_assistant_id_fkey"),
            ("tasks", "tasks_yandex_assistant_id_fkey"),
        ]
        for table, fk_name in targets:
            if not inspector.has_table(table):
                continue
            existing = {c['name'] for c in inspector.get_columns(table)}
            if 'yandex_assistant_id' in existing:
                continue
            with engine.connect() as conn:
                trans = conn.begin()
                try:
                    conn.execute(text(
                        f"ALTER TABLE {table} "
                        f"ADD COLUMN IF NOT EXISTS yandex_assistant_id UUID"
                    ))
                    conn.execute(text(
                        f"ALTER TABLE {table} "
                        f"ADD CONSTRAINT {fk_name} "
                        f"FOREIGN KEY (yandex_assistant_id) "
                        f"REFERENCES yandex_assistant_configs(id) ON DELETE SET NULL"
                    ))
                    conn.execute(text(
                        f"CREATE INDEX IF NOT EXISTS ix_{table}_yandex_assistant_id "
                        f"ON {table} (yandex_assistant_id)"
                    ))
                    trans.commit()
                    logger.info(f"✅ Added column {table}.yandex_assistant_id")
                except Exception as e:
                    trans.rollback()
                    logger.error(f"❌ Failed to add {table}.yandex_assistant_id: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_yandex_agent_columns error: {e}")


def ensure_agent_connectors_table():
    """
    Идемпотентно создаёт таблицу agent_connectors (внешние коннекторы агента
    через Composio: Google Calendar, Gmail).

    Миграции не трогаем — создаём таблицу через ORM-метаданные при старте, как и
    остальные agent-таблицы. Если таблица уже есть — no-op.
    """
    try:
        from sqlalchemy import inspect
        from backend.models.agent_connector import AgentConnector

        inspector = inspect(engine)
        if inspector.has_table('agent_connectors'):
            return

        AgentConnector.__table__.create(bind=engine, checkfirst=True)
        logger.info("✅ Created table agent_connectors")
    except Exception as e:
        logger.error(f"❌ ensure_agent_connectors_table error: {e}")


def ensure_agent_instagram_schema():
    """
    Идемпотентно доводит схему Instagram-коннектора:
      • колонки поллера в agent_connectors (external_account_id, last_poll_at) —
        явным ALTER, не полагаясь на универсальный доводчик (без них падает
        ЛЮБОЙ SELECT модели AgentConnector, т.е. весь /api/agent/connectors);
      • таблицы Instagram DM (agent_instagram_conversations,
        agent_instagram_messages) — через ORM-метаданные, как остальные
        agent-таблицы.
    """
    try:
        from sqlalchemy import text, inspect
        from backend.models.agent_instagram import (
            AgentInstagramConversation, AgentInstagramMessage,
        )

        ddl = [
            "ALTER TABLE agent_connectors ADD COLUMN IF NOT EXISTS external_account_id VARCHAR(64)",
            "ALTER TABLE agent_connectors ADD COLUMN IF NOT EXISTS last_poll_at TIMESTAMP",
        ]
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                for stmt in ddl:
                    conn.execute(text(stmt))
                trans.commit()
                logger.info("✅ agent_connectors: Instagram poller columns ensured")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ ensure agent_connectors instagram columns: {e}")

        inspector = inspect(engine)
        for model in (AgentInstagramConversation, AgentInstagramMessage):
            if not inspector.has_table(model.__tablename__):
                model.__table__.create(bind=engine, checkfirst=True)
                logger.info(f"✅ Created table {model.__tablename__}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_instagram_schema error: {e}")


def ensure_agent_telegram_account_tables():
    """
    Идемпотентно создаёт таблицы личного Telegram-аккаунта агента (MTProto):
    agent_telegram_accounts, agent_telegram_dialogs, agent_telegram_messages.
    Как и остальные agent-таблицы — через ORM-метаданные при старте.
    """
    try:
        from sqlalchemy import inspect
        from backend.models.agent_telegram_account import (
            AgentTelegramAccount, AgentTelegramDialog, AgentTelegramMessage,
        )

        inspector = inspect(engine)
        for model in (AgentTelegramAccount, AgentTelegramDialog, AgentTelegramMessage):
            if not inspector.has_table(model.__tablename__):
                model.__table__.create(bind=engine, checkfirst=True)
                logger.info(f"✅ Created table {model.__tablename__}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_telegram_account_tables error: {e}")


def ensure_agent_whatsapp_tables():
    """
    Идемпотентно создаёт таблицы WhatsApp агента (Evolution API):
    agent_whatsapp_accounts, agent_whatsapp_chats, agent_whatsapp_messages.
    """
    try:
        from sqlalchemy import inspect
        from backend.models.agent_whatsapp import (
            AgentWhatsAppAccount, AgentWhatsAppChat, AgentWhatsAppMessage,
        )

        inspector = inspect(engine)
        for model in (AgentWhatsAppAccount, AgentWhatsAppChat, AgentWhatsAppMessage):
            if not inspector.has_table(model.__tablename__):
                model.__table__.create(bind=engine, checkfirst=True)
                logger.info(f"✅ Created table {model.__tablename__}")
    except Exception as e:
        logger.error(f"❌ ensure_agent_whatsapp_tables error: {e}")


def ensure_connectors_agent_identity_migration():
    """
    Однократный сброс старых (пользовательских) подключений коннекторов в pending.

    После перехода на агентную identity Composio (вариант A) подключения,
    сделанные под общим user.id, больше не действуют — их нужно переподключить
    на каждом агенте. Идемпотентно: трогает только строки, чей composio_user_id
    НЕ агентного формата (новые имеют вид 'agent_<id>').
    """
    try:
        from sqlalchemy import text, inspect

        inspector = inspect(engine)
        if not inspector.has_table('agent_connectors'):
            return

        with engine.connect() as conn:
            trans = conn.begin()
            try:
                result = conn.execute(text(
                    "UPDATE agent_connectors "
                    "SET status='pending', connected_account_id=NULL, state_token=NULL "
                    "WHERE status='connected' "
                    "AND (composio_user_id IS NULL OR composio_user_id NOT LIKE 'agent%')"
                ))
                trans.commit()
                if result.rowcount:
                    logger.info(f"✅ Reset {result.rowcount} pre-agent-identity connectors to pending (reconnect needed)")
            except Exception as e:
                trans.rollback()
                logger.error(f"❌ connectors identity migration failed: {e}")
    except Exception as e:
        logger.error(f"❌ ensure_connectors_agent_identity_migration error: {e}")


@app.on_event("startup")
async def startup_event():
    """Application startup event"""
    try:
        logger.info("🚀 Starting WellcomeAI application v3.0...")
        
        # Простая проверка блокировки для Render
        lock_file_path = "/tmp/wellcome_migrations.lock"
        migration_completed = False

        # Колонки, без которых падает любой запрос к карточкам ассистентов, — сразу,
        # в каждом воркере (идемпотентно), не дожидаясь длинной цепочки под блокировкой
        ensure_eleven_voice_engine_columns()
        ensure_wallet_columns()
        ensure_plan_catalog()  # колонки каталога тарифов + Beauty-тарифы — до первого запроса с тарифом
        ensure_user_profile_columns()  # телефон, ниша, статус клиента в админке — до первого запроса
        ensure_plan_prices()  # цены тарифов из конфига в БД — в каждом воркере, до миграций
        ensure_chat_v2_columns()
        ensure_branding_columns()
        ensure_knowledge_v2_tables()
        ensure_crm_v2_columns()
        ensure_inbox_schema()
        ensure_booking_tables()
        ensure_team_tables()  # сотрудники кабинета — до первого запроса с их токеном
        ensure_order_tables()  # заказы магазинов и доставки
        ensure_finance_tables()  # расходы бизнеса и оплата мастеров (прибыль)
        ensure_live_voice_table()  # свои голоса GPT-Live (prompt-to-voice)
        ensure_gemini_voice_table()  # голоса библиотеки Gemini 4 Live, открытые владельцам
        ensure_wa_call_tables()  # звонки WhatsApp голосового агента (аккаунты шлюза wa-call-1)
        ensure_ig_requests_tables()  # Instagram: авто-принятие «Запросов» (вход instagrapi, зашифрованная сессия)

        # Векторный поиск по записям базы знаний: клиентов Pinecone/OpenAI создаём заранее,
        # чтобы первый поиск на звонке не платил за их создание. Сбой прогрева не мешает запуску.
        try:
            from backend.services import agent_knowledge_vectors as _kb_vectors
            _kb_vectors.spawn(_kb_vectors.warmup())
        except Exception as _e:
            logger.warning(f"⚠️ Прогрев векторного поиска пропущен: {_e}")

        try:
            # Для Render используем более простую блокировку
            if not os.path.exists(lock_file_path):
                # Создаем файл блокировки
                with open(lock_file_path, 'w') as lock_file:
                    lock_file.write(str(os.getpid()))
                
                logger.info("🔒 Running migrations and schema fixes...")
                
                # Шаг 1: Запускаем миграции
                run_migrations()
                
                # Шаг 2: Создаем базовые таблицы
                create_tables(engine)

                # Шаг 2.1: tasks — сразу, до долгих шагов (NOT NULL на contact_id ломал задачи агента)
                ensure_task_model_columns()

                # Шаг 2.1.1: вложения агента — до долгих шагов (поллеры пишут сразу)
                ensure_agent_attachment_columns()

                # Шаг 2.2: лишние NOT NULL / CHECK / короткие VARCHAR / ENUM из старой
                #    схемы — сразу, до долгих шагов (check_assistant_type ломал задачи агента)
                ensure_schema_constraints_match_models()

                # Шаг 3: Комплексная проверка и исправление схемы
                check_and_fix_all_missing_columns()
                
                # Шаг 4: Создаем таблицы ElevenLabs и проверяем колонки
                create_elevenlabs_tables()
                
                # Шаг 5: Создаем таблицу email_verifications
                create_email_verification_table()
                
                # Шаг 6: Создаем таблицу embed_configs
                create_embed_configs_table()
                
                # Шаг 7: Создаем таблицы Gemini
                create_gemini_tables()
                
                # Шаг 8: Создаем таблицы CRM (Contacts)
                create_crm_tables()
                
                # 🆕 Шаг 9: Создаем таблицы Grok
                create_grok_tables()

                # 🆕 Шаг 10: Создаем таблицы Cartesia
                create_cartesia_tables()

                # 🆕 Шаг 10.1: Создаем таблицы Yandex (SpeechKit Realtime)
                create_yandex_tables()

                # 🐟 Создаем таблицы Fish
                create_fish_tables()
                create_eleven_tables()
                ensure_dialog_indexes()

                # 🆕 Шаг 11: Сидинг данных системы кредитов (план agent + пакеты)
                seed_credits_data()

                # 🆕 Шаг 11.1: Разовый грант тестовых кредитов каскада всем юзерам
                backfill_cascade_trial_credits()

                # 🆕 Шаг 11.2: Гарантированный сид пакетов докупки каскада
                ensure_cascade_credit_packages()

                # 🆕 Шаг 11.25: Цены тарифов из конфига в subscription_plans
                ensure_plan_prices()

                # 🆕 Шаг 11.3: Устаревшие слаги моделей оркестратора → актуальные
                ensure_agent_orchestrator_model_migration()

                # 🆕 Шаг 12: Нормализация стадий воронки (calling → active)
                normalize_agent_contact_stages()

                # 🆕 Шаг 13: Колонка voice_additional_instructions в agent_configs
                ensure_agent_voice_instructions_column()

                # 🆕 Шаг 13.1: FK-колонки каскад-голоса (agent_configs + tasks)
                ensure_agent_cascade_voice_columns()

                # 🆕 Шаг 13.2: FK-колонки fish-голоса (agent_configs + tasks)
                ensure_agent_fish_voice_columns()

                # 🆕 Шаг 13.21: FK-колонки eleven-голоса (agent_configs + tasks)
                ensure_agent_eleven_voice_columns()

                # 🆕 Шаг 13.25: Недостающие колонки tasks из модели Task
                #    (cartesia_assistant_id + агентно-оркестраторные поля)
                ensure_task_model_columns()

                # 🆕 Шаг 13.3: FK задач на ассистентов → ON DELETE SET NULL
                ensure_task_assistant_fk_on_delete()

                # 🆕 Шаг 14: Колонки базы знаний (Pinecone) в agent_configs
                ensure_agent_knowledge_base_columns()

                # 🆕 Шаг 15: Колонки публичного HTTP-канала в agent_configs
                ensure_agent_public_access_columns()

                # 🆕 Шаг 16: Колонка вебхука оркестратора в agent_configs
                ensure_agent_webhook_columns()

                # 🆕 Шаг 17: Колонка первой фразы для входящих в agent_configs
                ensure_agent_inbound_first_phrase_column()

                # 🆕 Шаг 18: Таблица внешних коннекторов агента (Composio)
                ensure_agent_connectors_table()

                # 🆕 Шаг 19: Сброс старых (пользовательских) коннекторов в pending
                #            после перехода на агентную identity Composio (вариант A)
                ensure_connectors_agent_identity_migration()

                # 🆕 Шаг 20: Правила ON DELETE для FK голосовых ассистентов → SET NULL
                #            (чтобы удаление ассистента не сносило/не блокировало агента)
                ensure_voice_assistant_fk_rules()

                # 🆕 Шаг 21: Таблицы личного Telegram-аккаунта агента (MTProto)
                ensure_agent_telegram_account_tables()

                # 🆕 Шаг 21.5: Схема Instagram-коннектора (колонки поллера в
                #    agent_connectors + таблицы agent_instagram_*)
                ensure_agent_instagram_schema()

                # 🆕 Шаг 21.6: Таблицы WhatsApp агента (Evolution API)
                ensure_agent_whatsapp_tables()

                # 🆕 Шаг 22: FK-колонки yandex_assistant_id (агент + задачи)
                ensure_yandex_agent_columns()

                # 🆕 Шаг 22.5: Колонки Finik в payment_transactions
                #    (finik_transaction_id + уникальный индекс, payment_url)
                ensure_payment_finik_columns()

                # 🆕 Шаг 23: Универсальный доводчик — все недостающие колонки
                #    всех моделей (запускается ПОСЛЕ специализированных шагов,
                #    чтобы не перехватывать их FK-колонки)
                ensure_all_model_columns()

                # 🆕 Шаг 24: Ограничения БД → как в моделях (повтор после всех
                #    шагов: досозданные выше колонки тоже сверяются)
                ensure_schema_constraints_match_models()

                migration_completed = True
                logger.info("✅ All migrations and schema fixes completed")
                
            else:
                logger.info("⏳ Waiting for migrations to complete...")
                # Ждем завершения миграций
                max_wait = 60
                waited = 0
                while os.path.exists(lock_file_path) and waited < max_wait:
                    await asyncio.sleep(1)
                    waited += 1
                
                if waited >= max_wait:
                    logger.warning("⚠️ Migration timeout, proceeding anyway")
                
        except Exception as e:
            logger.error(f"❌ Migration error: {str(e)}")
            if not settings.PRODUCTION:
                raise
        finally:
            # Удаляем файл блокировки
            if migration_completed:
                try:
                    if os.path.exists(lock_file_path):
                        os.remove(lock_file_path)
                except Exception as e:
                    logger.error(f"Error removing lock file: {e}")
        
        # ✅ УПРОЩЁННАЯ ЛОГИКА: Всегда запускаем scheduler в Render
        try:
            logger.info("🔄 Starting background schedulers...")
            
            # Все фоновые циклы — в отдельном потоке со своим event loop
            # (backend/core/background_loop.py): их синхронные запросы к БД
            # больше не останавливают звук звонков в основном loop'е воркера.
            from backend.core.background_loop import start_background_jobs
            start_background_jobs(background_jobs())
            logger.info("✅ Background jobs started in a separate thread: subscription checker, "
                        "task scheduler (30s), subscription blocker (5m), Telegram poller (TG_POLL_SECONDS), Instagram poller (IG_POLL_SECONDS), "
                        "weekly jobs (Sun 21:00 report + Mon 10:00 nurture, Bishkek)")

        except Exception as e:
            logger.error(f"❌ Error starting schedulers: {str(e)}")
        
        # Логирование инициализации Email Verification
        try:
            logger.info("📧 Email Verification API initialized")
            logger.info(f"   Send code: {settings.HOST_URL}/api/email-verification/send")
            logger.info(f"   Resend code: {settings.HOST_URL}/api/email-verification/resend")
            logger.info(f"   Verify code: {settings.HOST_URL}/api/email-verification/verify")
            logger.info(f"   Status: {settings.HOST_URL}/api/email-verification/status/{{email}}")
        except Exception as e:
            logger.error(f"❌ Error initializing Email Verification: {str(e)}")
        
        # Логирование инициализации Voximplant интеграции
        try:
            logger.info("📞 Voximplant integration initialized")
            logger.info(f"   WebSocket endpoint: {settings.HOST_URL}/api/voximplant/ws/{{assistant_id}}")
            logger.info(f"   Demo endpoint: {settings.HOST_URL}/api/voximplant/ws/demo")
            logger.info(f"   Test endpoint: {settings.HOST_URL}/api/voximplant/test")
        except Exception as e:
            logger.error(f"❌ Error initializing Voximplant integration: {str(e)}")
        
        # Eleven-ассистенты (OpenAI Realtime текст + ElevenLabs TTS на серверном ключе)
        logger.info(
            f"🎙️ Eleven assistants: {settings.HOST_URL}/api/eleven-assistants/, ws {settings.HOST_URL}/ws/eleven/{{id}} "
            f"(ELEVENLABS_API_KEY {'configured' if settings.ELEVENLABS_API_KEY else 'NOT configured'})"
        )
        
        # Логирование инициализации Conversations API
        try:
            logger.info("💬 Conversations API initialized")
            logger.info(f"   List endpoint: {settings.HOST_URL}/api/conversations")
            logger.info(f"   Sessions endpoint: {settings.HOST_URL}/api/conversations/sessions")
            logger.info(f"   Detail endpoint: {settings.HOST_URL}/api/conversations/{{id}}")
            logger.info(f"   Stats endpoint: {settings.HOST_URL}/api/conversations/stats")
            logger.info(f"   By caller endpoint: {settings.HOST_URL}/api/conversations/by-caller/{{phone}}")
        except Exception as e:
            logger.error(f"❌ Error initializing Conversations API: {str(e)}")
        
        # Логирование инициализации CRM API
        try:
            logger.info("📇 CRM API initialized")
            logger.info(f"   List contacts: GET {settings.HOST_URL}/api/contacts")
            logger.info(f"   Get contact: GET {settings.HOST_URL}/api/contacts/{{id}}")
            logger.info(f"   Create/Update: POST {settings.HOST_URL}/api/contacts")
            logger.info(f"   Update: PUT {settings.HOST_URL}/api/contacts/{{id}}")
            logger.info(f"   Update status: PATCH {settings.HOST_URL}/api/contacts/{{id}}/status")
            logger.info(f"   Delete: DELETE {settings.HOST_URL}/api/contacts/{{id}}")
            logger.info("   Features:")
            logger.info("     - Auto-create contacts from phone calls")
            logger.info("     - Link all conversations to contacts")
            logger.info("     - Contact statuses: new, active, client, archived")
            logger.info("     - Search and filtering")
        except Exception as e:
            logger.error(f"❌ Error initializing CRM API: {str(e)}")
        
        # ✅ Логирование инициализации Tasks API
        try:
            logger.info("📅 Tasks API initialized")
            logger.info(f"   List tasks: GET {settings.HOST_URL}/api/contacts/{{contact_id}}/tasks")
            logger.info(f"   Create task: POST {settings.HOST_URL}/api/contacts/{{contact_id}}/tasks")
            logger.info(f"   Delete task: DELETE {settings.HOST_URL}/api/contacts/tasks/{{task_id}}")
            logger.info("   Features:")
            logger.info("     - Schedule automated calls to contacts")
            logger.info("     - Support for OpenAI and Gemini assistants")
            logger.info("     - Automatic execution via Task Scheduler")
            logger.info("     - Natural language time parsing (e.g., 'tomorrow at 3pm')")
            logger.info("     - Task statuses: scheduled, pending, completed, failed, cancelled")
            logger.info(f"   Task Scheduler runs every 30 seconds")
        except Exception as e:
            logger.error(f"❌ Error initializing Tasks API: {str(e)}")
        
        # Логирование инициализации Embeds API
        try:
            logger.info("🎨 Embeds API initialized")
            logger.info(f"   Create embed: POST {settings.HOST_URL}/api/embeds")
            logger.info(f"   List user embeds: GET {settings.HOST_URL}/api/embeds/user/me")
            logger.info(f"   Public embed page: GET {settings.HOST_URL}/embed/{{embed_code}}")
            logger.info(f"   Example: {settings.HOST_URL}/embed/w_abc123def456")
            logger.info("   Usage: <iframe src='https://voksyai.online/embed/w_YOUR_CODE' width='100%' height='800px'></iframe>")
        except Exception as e:
            logger.error(f"❌ Error initializing Embeds API: {str(e)}")
        
        # Логирование инициализации Gemini Live API
        try:
            logger.info("🤖 Google Gemini Live API initialized")
            logger.info(f"   WebSocket endpoint: {settings.HOST_URL}/ws/gemini/{{assistant_id}}")
            logger.info(f"   Model: gemini-2.5-flash-native-audio-preview-09-2025")
            logger.info(f"   Health check: {settings.HOST_URL}/gemini/health")
            logger.info(f"   Info: {settings.HOST_URL}/gemini/info")
            logger.info("   Features:")
            logger.info("     - Real-time audio (16kHz in, 24kHz out)")
            logger.info("     - Automatic VAD (voice activity detection)")
            logger.info("     - Manual function calling")
            logger.info("     - Thinking mode (configurable)")
            logger.info("     - Screen context support")
            logger.info("     - 30 HD voices, 24 languages")
        except Exception as e:
            logger.error(f"❌ Error initializing Gemini Live API: {str(e)}")
        
        # Логирование инициализации Gemini Assistants API
        try:
            logger.info("🤖 Gemini Assistants CRUD API initialized")
            logger.info(f"   List: GET {settings.HOST_URL}/api/gemini-assistants")
            logger.info(f"   Get: GET {settings.HOST_URL}/api/gemini-assistants/{{id}}")
            logger.info(f"   Create: POST {settings.HOST_URL}/api/gemini-assistants")
            logger.info(f"   Update: PUT {settings.HOST_URL}/api/gemini-assistants/{{id}}")
            logger.info(f"   Delete: DELETE {settings.HOST_URL}/api/gemini-assistants/{{id}}")
            logger.info(f"   Embed code: GET {settings.HOST_URL}/api/gemini-assistants/{{id}}/embed-code")
            logger.info(f"   Verify Sheet: POST {settings.HOST_URL}/api/gemini-assistants/{{id}}/verify-sheet")
        except Exception as e:
            logger.error(f"❌ Error initializing Gemini Assistants API: {str(e)}")
        
        # 🆕 v3.0: Логирование инициализации Grok Voice API
        try:
            logger.info("🤖 xAI Grok Voice Agent API initialized")
            logger.info(f"   WebSocket (web): {settings.HOST_URL}/ws/grok/{{assistant_id}}")
            logger.info(f"   WebSocket (telephony): {settings.HOST_URL}/ws/grok/voximplant/{{assistant_id}}")
            logger.info(f"   WebSocket (custom): {settings.HOST_URL}/ws/grok/custom/{{assistant_id}}?sample_rate=X")
            logger.info(f"   API endpoint: wss://api.x.ai/v1/realtime")
            logger.info(f"   Health check: {settings.HOST_URL}/grok/health")
            logger.info(f"   Info: {settings.HOST_URL}/grok/info")
            logger.info("   Features:")
            logger.info("     - Native G.711 μ-law telephony (no codec conversion)")
            logger.info("     - 5 voices: Ara, Rex, Sal, Eve, Leo")
            logger.info("     - Native web_search tool")
            logger.info("     - Native x_search (Twitter) tool")
            logger.info("     - Native file_search (vector store) tool")
            logger.info("     - PCM 8-48kHz for web")
            logger.info("     - Server-side VAD")
        except Exception as e:
            logger.error(f"❌ Error initializing Grok Voice API: {str(e)}")
        
        # 🆕 v3.0: Логирование инициализации Grok Assistants API
        try:
            logger.info("🤖 Grok Assistants CRUD API initialized")
            logger.info(f"   List: GET {settings.HOST_URL}/api/grok-assistants")
            logger.info(f"   Get: GET {settings.HOST_URL}/api/grok-assistants/{{id}}")
            logger.info(f"   Create: POST {settings.HOST_URL}/api/grok-assistants")
            logger.info(f"   Update: PUT {settings.HOST_URL}/api/grok-assistants/{{id}}")
            logger.info(f"   Delete: DELETE {settings.HOST_URL}/api/grok-assistants/{{id}}")
            logger.info(f"   Conversations: GET {settings.HOST_URL}/api/grok-assistants/{{id}}/conversations")
            logger.info(f"   Embed code: GET {settings.HOST_URL}/api/grok-assistants/{{id}}/embed-code")
            logger.info(f"   Voices: GET {settings.HOST_URL}/api/grok-assistants/voices/list")
        except Exception as e:
            logger.error(f"❌ Error initializing Grok Assistants API: {str(e)}")
        
        # Логирование инициализации Partners API
        try:
            logger.info("🤝 Partners API initialized")
            logger.info(f"   Dashboard: GET {settings.HOST_URL}/api/partners/dashboard")
            logger.info(f"   Referrals: GET {settings.HOST_URL}/api/partners/referrals")
            logger.info(f"   Generate link: GET {settings.HOST_URL}/api/partners/generate-link")
            logger.info(f"   Commission rate: 30%")
            logger.info("   Features:")
            logger.info("     - Auto-activation for all users")
            logger.info("     - UTM tracking (utm_source=partner)")
            logger.info("     - Referral code format: XX123456")
            logger.info("     - Commission on paid subscriptions")
        except Exception as e:
            logger.error(f"❌ Error initializing Partners API: {str(e)}")
        
        logger.info("✅ Application started successfully (v3.0 with Grok Voice API)")

        # Всё, что создано при старте (модули, ORM, роутеры), живёт до конца процесса: убираем его из обхода
        # сборщика мусора, чтобы полные проходы gc были короче и не замораживали звук звонков (23.11.2026).
        try:
            gc.collect()
            gc.freeze()
            logger.info(f"🧊 gc.freeze: {gc.get_freeze_count()} объектов старта исключены из сборки мусора")
        except Exception as e:
            logger.warning(f"gc.freeze не выполнен: {e}")
        
    except Exception as e:
        logger.error(f"❌ Startup error: {str(e)}", exc_info=True)
        if not settings.PRODUCTION:
            raise

# ============================================================================
# ROOT ROUTES
# ============================================================================

@app.get("/")
async def serve_landing():
    """
    Serve React landing page.
    UTM parameters are handled client-side by the React app.
    """
    return FileResponse("backend/static/landing/index.html")


@app.get("/ru")
@app.get("/ru/")
async def serve_landing_ru():
    """
    Serve Russian version of the React landing page (prerendered, `/` is Kyrgyz).
    """
    return FileResponse("backend/static/landing/ru/index.html")


# ============================================================================
# SEO: страницы услуг, robots.txt, sitemap.xml, llms.txt (07.11.2026)
# ============================================================================
# Страницы услуг пререндерит frontend/scripts/prerender.mjs (список — frontend/src/seo/services.js):
#   ky: /<slug>/ → backend/static/landing/<slug>/index.html, ru: /ru/<slug>/ → landing/ru/<slug>/index.html
SEO_SERVICE_SLUGS = ("voice-agent", "whatsapp-chatbot", "crm", "analytics", "sales-agent", "beauty-salon")
_LANDING_DIR = "backend/static/landing"


def _service_page(path: str):
    full = os.path.join(_LANDING_DIR, path, "index.html")
    if not os.path.isfile(full):
        return RedirectResponse(url="/", status_code=302)
    return FileResponse(full, headers={"Cache-Control": "no-cache"})


def _page_route(rel: str):
    # Без параметров у обработчика: иначе FastAPI взял бы их из ?query
    async def handler():
        return _service_page(rel)
    return handler


def _redirect_route(target: str):
    async def handler():
        return RedirectResponse(url=target, status_code=301)
    return handler


for _slug in SEO_SERVICE_SLUGS:
    app.add_api_route(f"/{_slug}/", _page_route(_slug), methods=["GET", "HEAD"], include_in_schema=False)
    app.add_api_route(f"/ru/{_slug}/", _page_route(os.path.join("ru", _slug)), methods=["GET", "HEAD"],
                      include_in_schema=False)
    app.add_api_route(f"/{_slug}", _redirect_route(f"/{_slug}/"), methods=["GET", "HEAD"], include_in_schema=False)
    app.add_api_route(f"/ru/{_slug}", _redirect_route(f"/ru/{_slug}/"), methods=["GET", "HEAD"],
                      include_in_schema=False)

# Страница салона (Voksy Beauty, шаг 1.5) — одна страница static/salon.html на трёх адресах:
#   /beauty/<slug> — витрина салона с записью по шагам; /p/<slug> — то же для других ниш с записью;
#   /b/<slug> — только запись (QR, кнопка-виджет на сайте клиента, ссылка из бота и напоминаний).
# Данные страница берёт из /api/public/booking/<slug>; <head> (название, описание, превью ссылки для
# WhatsApp/Telegram/Instagram — они не выполняют JS, разметка JSON-LD для Google) собирается здесь.
# Обработчик синхронный: запрос к базе не должен стоять в цикле событий звонков.
def _salon_page_response(slug: str, mode: str, request: Request):
    from starlette.responses import Response as _Resp
    from backend.services import salon_page as sp
    if not sp.is_valid_slug(slug):
        return RedirectResponse(url="/", status_code=302)
    path = os.path.join(os.getcwd(), "backend/static/salon.html")
    try:
        if _STATIC_FILES is not None:
            body, _etag = _STATIC_FILES._versioned_html(path, os.stat(path))
            text = body.decode("utf-8")
        else:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
    except OSError:
        return RedirectResponse(url="/", status_code=302)
    head, status = "<title>Онлайн-запись</title>", 200
    from backend.db.session import SessionLocal
    db = SessionLocal()
    try:
        from backend.models.booking import BookingPage
        from backend.models.user import User as _User
        page = db.query(BookingPage).filter(BookingPage.slug == slug.lower()).first()
        owner = db.get(_User, page.user_id) if page is not None else None
        if page is None or owner is None or not owner.is_active or not page.enabled:
            head, status = "<title>Страница не найдена</title>\n  <meta name=\"robots\" content=\"noindex\">", 404
        else:
            view = sp.public_view(db, page, owner)
            host = (getattr(settings, "HOST_URL", "") or "").rstrip("/") or str(request.base_url).rstrip("/")
            head = sp.head_html(view, host, view["page_path"])
            if mode == "book":    # прямая запись — не отдельная страница для поиска
                head += '\n  <meta name="robots" content="noindex">'
    except Exception as e:
        logger.warning(f"[SALON-PAGE] head for {slug}: {e}")
    finally:
        db.close()
    text = text.replace("<!--SALON_HEAD-->", head, 1).replace('data-mode="page"', f'data-mode="{mode}"', 1)
    return _Resp(content=text, status_code=status, media_type="text/html",
                 headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})


@app.get("/beauty/{slug}", include_in_schema=False)
def salon_public_page(slug: str, request: Request):
    return _salon_page_response(slug, "page", request)


@app.get("/p/{slug}", include_in_schema=False)
def business_public_page(slug: str, request: Request):
    return _salon_page_response(slug, "page", request)


@app.get("/b/{slug}", include_in_schema=False)
def booking_public_page(slug: str, request: Request):
    return _salon_page_response(slug, "book", request)


# Лист ожидания (Voksy Beauty, шаг 2.4): /w/<токен> — ответ на «освободилось время» (Записаться / Не подходит).
@app.get("/w/{token}", include_in_schema=False)
def waitlist_offer_page(token: str):
    from starlette.responses import Response as _Resp
    path = os.path.join(os.getcwd(), "backend/static/wait.html")
    try:
        if _STATIC_FILES is not None:
            body, _etag = _STATIC_FILES._versioned_html(path, os.stat(path))
            text = body.decode("utf-8")
        else:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
    except OSError:
        return RedirectResponse(url="/", status_code=302)
    return _Resp(content=text, media_type="text/html",
                 headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex"})


# «Мои записи» (Voksy Beauty, шаг 2.5): /m/<токен> — записи клиента в салоне без входа: перенести, отменить,
# подтвердить, записаться снова, отзыв, лист ожидания. Страница static/my.html, данные — /api/public/client/<токен>.
@app.get("/m/{token}", include_in_schema=False)
def client_cabinet_page(token: str):
    import html as _html
    from starlette.responses import Response as _Resp
    path = os.path.join(os.getcwd(), "backend/static/my.html")
    try:
        if _STATIC_FILES is not None:
            body, _etag = _STATIC_FILES._versioned_html(path, os.stat(path))
            text = body.decode("utf-8")
        else:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
    except OSError:
        return RedirectResponse(url="/", status_code=302)
    name = ""
    from backend.services import client_cabinet as _cc
    if _cc.parse_token(token) is not None:
        from backend.db.session import SessionLocal
        db = SessionLocal()
        try:
            cl = _cc.resolve(db, token)
            name = _cc._salon_out(db, cl)["name"]
        except Exception:
            name = ""
        finally:
            db.close()
    e = lambda s: _html.escape(s or "", quote=True)   # noqa: E731
    title = f"Мои записи — {name}" if name else "Мои записи"
    head = (f"<title>{e(title)}</title>\n  <meta name=\"robots\" content=\"noindex\">\n"
            f"  <meta property=\"og:title\" content=\"{e(title)}\">\n"
            "  <meta property=\"og:description\" content=\"Ваши записи в салоне: перенести, отменить или записаться снова.\">")
    text = text.replace("<!--MY_HEAD-->", head, 1)
    return _Resp(content=text, media_type="text/html",
                 headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff", "X-Robots-Tag": "noindex",
                          "Referrer-Policy": "no-referrer"})


# «Оцените визит» (Voksy Beauty, шаг 2.3): ссылка /r/<токен> из сообщения после визита (вставка {оценить}).
# Страница static/review.html; заголовок с названием салона — для превью ссылки в WhatsApp/Telegram.
@app.get("/r/{token}", include_in_schema=False)
def review_public_page(token: str, request: Request):
    import html as _html
    from starlette.responses import Response as _Resp
    path = os.path.join(os.getcwd(), "backend/static/review.html")
    try:
        if _STATIC_FILES is not None:
            body, _etag = _STATIC_FILES._versioned_html(path, os.stat(path))
            text = body.decode("utf-8")
        else:
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
    except OSError:
        return RedirectResponse(url="/", status_code=302)
    name = ""
    from backend.services import reviews_service
    if reviews_service.booking_id_from_token(token) is not None:
        from backend.db.session import SessionLocal
        db = SessionLocal()
        try:
            name = reviews_service.link_state(db, token)["salon"]["name"]
        except Exception:
            name = ""
        finally:
            db.close()
    e = lambda s: _html.escape(s or "", quote=True)   # noqa: E731
    title = f"Оцените визит — {name}" if name else "Оцените визит"
    head = (f"<title>{e(title)}</title>\n  <meta name=\"robots\" content=\"noindex\">\n"
            f"  <meta property=\"og:title\" content=\"{e(title)}\">\n"
            "  <meta property=\"og:description\" content=\"Пара секунд: поставьте звёзды и напишите, как всё прошло.\">")
    text = text.replace("<!--REVIEW_HEAD-->", head, 1)
    return _Resp(content=text, media_type="text/html",
                 headers={"Cache-Control": "no-cache", "X-Content-Type-Options": "nosniff"})


# Публичные страницы в /static, которые можно индексировать; остальные (кабинет) — noindex
PUBLIC_STATIC_PAGES = {
    "/static/privacy-policy.html", "/static/terms-of-service.html", "/static/public-offer.html",
    "/static/payment-terms.html", "/static/prompts-wiki.html", "/static/api-docs.html",
    "/static/agent-api-docs.html",
}

# ИИ-краулеры: явно разрешаем (ChatGPT, Gemini/Google, Perplexity, Claude, Яндекс, Bing) —
# правила те же, что для всех, просто отдельной группой, чтобы сайт попадал в ИИ-поиск.
_AI_BOTS = ("GPTBot", "OAI-SearchBot", "ChatGPT-User", "Google-Extended", "PerplexityBot",
            "ClaudeBot", "Claude-SearchBot", "Applebot-Extended", "YandexBot", "Bingbot")


def _robots_rules() -> str:
    lines = ["Allow: /"]
    lines += [f"Allow: {p}" for p in sorted(PUBLIC_STATIC_PAGES)]
    lines += ["Disallow: /api/", "Disallow: /ws/", "Disallow: /embed/", "Disallow: /static/*.html"]
    return "\n".join(lines)


@app.get("/robots.txt", include_in_schema=False)
async def robots_txt():
    from fastapi.responses import PlainTextResponse
    rules = _robots_rules()
    groups = [f"User-agent: *\n{rules}"]
    groups += [f"User-agent: {bot}\n{rules}" for bot in _AI_BOTS]
    body = "\n\n".join(groups)
    # Яндекс: не плодить дубли из-за меток рекламы и реферальных ссылок
    body += "\n\nUser-agent: Yandex\n" + rules + "\nClean-param: utm_source&utm_medium&utm_campaign&utm_content&utm_term&ref&signup /"
    body += "\n\nSitemap: https://voksyai.online/sitemap.xml\n"
    return PlainTextResponse(body, headers={"Cache-Control": "public, max-age=3600"})


@app.get("/sitemap.xml", include_in_schema=False)
async def sitemap_xml():
    return FileResponse(os.path.join(_LANDING_DIR, "sitemap.xml"), media_type="application/xml",
                        headers={"Cache-Control": "public, max-age=3600"})


@app.get("/llms.txt", include_in_schema=False)
async def llms_txt():
    return FileResponse(os.path.join(_LANDING_DIR, "llms.txt"), media_type="text/plain; charset=utf-8",
                        headers={"Cache-Control": "public, max-age=3600"})


# ============================================================================
# Мобильное приложение (26.11.2026). Android — настоящее приложение (Trusted Web Activity: тот же
# кабинет внутри, без адресной строки), проект mobile/android/, пакет online.voksyai.app; скачивается
# с сайта файлом .apk со страницы /app. iPhone — «Поделиться → На экран Домой» (Apple не даёт ставить
# приложения с сайта). Без /.well-known/assetlinks.json Android покажет приложение с адресной строкой.
# ============================================================================
ANDROID_PACKAGE = "online.voksyai.app"
# SHA-256 сертификата, которым подписан APK на сайте (ключ — у владельца, не в репозитории). После
# публикации в Google Play добавьте отпечаток ключа Google (Play Console → Целостность приложения)
# в env ANDROID_APP_SHA256 (через запятую) — без этого версия из Google Play откроется с адресной строкой.
ANDROID_APP_SHA256 = ("16:77:F7:24:BC:99:E0:80:66:D5:9A:4B:38:E4:E9:6B:2D:17:81:89:B4:18:EF:CF:12:FC:00:53:E5:27:31:3D",)
ANDROID_APK_PATH = "backend/static/download/voksy-ai.apk"


def android_fingerprints() -> list:
    out = []
    extra = [f for f in os.getenv("ANDROID_APP_SHA256", "").replace(";", ",").split(",")]
    for fp in list(ANDROID_APP_SHA256) + extra:
        fp = fp.strip().upper()
        if re.fullmatch(r"([0-9A-F]{2}:){31}[0-9A-F]{2}", fp) and fp not in out:
            out.append(fp)
    return out


@app.get("/.well-known/assetlinks.json", include_in_schema=False)
async def android_assetlinks():
    return JSONResponse([{
        "relation": ["delegate_permission/common.handle_all_urls"],
        "target": {"namespace": "android_app", "package_name": ANDROID_PACKAGE,
                   "sha256_cert_fingerprints": android_fingerprints()},
    }], headers={"Cache-Control": "public, max-age=3600"})


@app.get("/app", include_in_schema=False)
@app.get("/app/", include_in_schema=False)
async def app_download_page():
    """Страница «Скачать приложение»: Android — файл .apk, iPhone — на экран «Домой», компьютер — QR."""
    return FileResponse("backend/static/app-download.html", media_type="text/html",
                        headers={"Cache-Control": "no-cache"})


@app.get("/download/voksy-ai.apk", include_in_schema=False)
async def app_download_apk():
    if not os.path.isfile(ANDROID_APK_PATH):
        from starlette.exceptions import HTTPException as _HTTPExc
        raise _HTTPExc(status_code=404)
    return FileResponse(ANDROID_APK_PATH, media_type="application/vnd.android.package-archive",
                        filename="Voksy-AI.apk", headers={"Cache-Control": "no-cache"})


# IndexNow (Яндекс и Bing; поиск ChatGPT опирается на индекс Bing): ключ в env INDEXNOW_KEY,
# файл-подтверждение /<ключ>.txt; отправка адресов — scripts/indexnow_ping.py после деплоя.
@app.get("/{key}.txt", include_in_schema=False)
async def indexnow_key(key: str):
    from fastapi.responses import PlainTextResponse
    expected = os.getenv("INDEXNOW_KEY", "").strip()
    if expected and key == expected:
        return PlainTextResponse(expected)
    from starlette.exceptions import HTTPException as _HTTPExc
    raise _HTTPExc(status_code=404)


@app.get("/health")
async def health_check():
    """
    Health check for deployment platforms.

    db_pool — занятость пула соединений ЭТОГО воркера (запрос попадает в один из воркеров gunicorn).
    Пул полон дольше DB_HEALTH_FULL_SEC (90 с) — воркер «живой, но мёртвый»: его запросы ждут соединение
    и падают 500. Тогда ответ 503, чтобы проверка Render (если путь /health задан в настройках сервиса)
    увидела проблему. В базу не ходит.
    """
    from backend.db.session import pool_status
    from backend.core import worker_memory
    pool = pool_status()
    limit_s = float(os.getenv("DB_HEALTH_FULL_SEC", "90") or 90)
    if pool.get("full_for_s", 0) >= limit_s > 0:
        logger.error(f"[HEALTH] пул БД воркера полон {pool.get('full_for_s')} с: {pool}")
        return JSONResponse(status_code=503, content={"status": "db_pool_exhausted", "db_pool": pool})
    return {
        "status": "healthy",
        "db_pool": pool,
        "worker": worker_memory.status(),
        "service": "wellcome-ai",
        "version": "3.0.0",  # 🆕 Обновлена версия
        "features": {
            "openai_realtime": True,
            "gemini_live": True,
            "gemini_assistants_crud": True,
            "grok_voice": True,  # 🆕 v3.0
            "grok_assistants_crud": True,  # 🆕 v3.0
            "eleven_assistants": True,  # OpenAI text + ElevenLabs TTS
            "voximplant": True,
            "embeds": True,
            "email_verification": True,
            "crm": True,
            "tasks": True,
            "task_scheduler": True,
            "partners": True,
            "utm_tracking": True
        }
    }


@app.on_event("shutdown")
async def shutdown_event():
    """Application shutdown event"""
    logger.info("🛑 Application stopped")
