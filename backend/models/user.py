# backend/models/user.py
"""
Модель пользователя для приложения WellcomeAI.
Представляет пользователя с данными аутентификации и профиля.
✅ ОБНОВЛЕНО: Добавлено поле email_verified для верификации email
✅ ОБНОВЛЕНО: Добавлено поле gemini_api_key для Google Gemini API
✅ ОБНОВЛЕНО v2.8: Добавлены поля Voximplant для автоматических звонков
✅ ОБНОВЛЕНО v2.9: Добавлено поле grok_api_key для xAI Grok Voice API
✅ ОБНОВЛЕНО v3.9: Добавлены поля Telegram для уведомлений о звонках
"""

import uuid
from sqlalchemy import Column, String, Boolean, JSON, DateTime, Integer, ForeignKey, Text
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.sql import func
from .pinecone_config import PineconeConfig
from .base import Base, BaseModel


class User(Base, BaseModel):
    """
    Модель пользователя, представляющая пользователей приложения.
    """
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    email = Column(String, unique=True, nullable=False, index=True)
    password_hash = Column(String, nullable=False)
    first_name = Column(String, nullable=True)
    last_name = Column(String, nullable=True)
    company_name = Column(String, nullable=True)
    openai_api_key = Column(String, nullable=True)
    elevenlabs_api_key = Column(String, nullable=True)
    gemini_api_key = Column(String, nullable=True)  # Google Gemini API key
    grok_api_key = Column(String, nullable=True)    # ✅ v2.9: xAI Grok API key
    cartesia_api_key = Column(String, nullable=True)  # ✅ v4.0: Cartesia TTS API key
    fish_api_key = Column(String, nullable=True)      # ✅ Fish Audio TTS API key
    openrouter_api_key = Column(String(255), nullable=True)  # ✅ Cascade: OpenRouter API key
    yandex_api_key = Column(String, nullable=True)    # ✅ Yandex Cloud API key (SpeechKit Realtime)
    yandex_folder_id = Column(String(100), nullable=True)  # ✅ Yandex Cloud folder ID

    # ✅ v2.8: Voximplant настройки для автоматических звонков
    voximplant_account_id = Column(String(100), nullable=True)
    voximplant_api_key = Column(String(500), nullable=True)
    voximplant_rule_id = Column(String(100), nullable=True)
    voximplant_caller_id = Column(String(50), nullable=True)
    
    # ✅ НОВОЕ v3.9: Telegram настройки для уведомлений о звонках
    telegram_bot_token = Column(String(100), nullable=True)
    telegram_chat_id = Column(String(50), nullable=True)  # Может быть отрицательным для групп/каналов

    # ✅ НОВОЕ v4.0: Webhook настройки для уведомлений о завершённых диалогах
    webhook_url = Column(String(500), nullable=True)
    webhook_enabled = Column(Boolean, default=False, nullable=False, index=True)

    subscription_plan = Column(String, default="free")
    usage_tokens = Column(Integer, default=0)
    last_login = Column(DateTime(timezone=True), nullable=True)
    google_sheets_token = Column(JSON, nullable=True)
    google_sheets_authorized = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True)
    email_verified = Column(Boolean, default=False, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), server_default=func.now())
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    
    # Новые поля для системы тарификации
    subscription_plan_id = Column(UUID(as_uuid=True), ForeignKey("subscription_plans.id"), nullable=True)
    subscription_start_date = Column(DateTime(timezone=True), nullable=True)
    subscription_end_date = Column(DateTime(timezone=True), nullable=True)
    is_trial = Column(Boolean, default=True)
    is_admin = Column(Boolean, default=False)
    payment_status = Column(String(50), nullable=True)

    # ✅ Персональный API-ключ Voksy AI (внешние интеграции: Claude Code и т.п.).
    # Сам ключ (vfy_...) НЕ хранится — только SHA-256-хэш; префикс показываем в UI.
    api_key_hash = Column(String(64), nullable=True, unique=True, index=True)
    api_key_prefix = Column(String(20), nullable=True)
    api_key_created_at = Column(DateTime(timezone=True), nullable=True)

    # ✅ Система кредитов оркестратора Voksy AI Agent (тариф `agent`)
    # Поля добавлены в БД вручную через SQL (см. ТЗ раздел 2.1).
    credits_balance = Column(Integer, default=0, nullable=False)
    agent_trial_used = Column(Boolean, default=False, nullable=False)
    agent_trial_started_at = Column(DateTime(timezone=True), nullable=True)
    agent_subscription_blocked = Column(Boolean, default=False, nullable=False, index=True)

    # ✅ Кредиты каскад-ассистентов (LLM gpt-realtime-2.1-mini на серверном ключе).
    # Отдельный кошелёк, независимый от кредитов оркестратора (credits_balance)
    # и от подписки agent. Доступен на всех тарифах (включая free).
    # Колонки добавляются в БД startup-ALTER (см. app.py fix_missing_columns).
    cascade_credits_balance = Column(Integer, default=0, nullable=False)
    cascade_trial_granted = Column(Boolean, default=False, nullable=False)

    # Кошелёк в сомах: минуты голосовых моделей (backend/services/wallet_service.py).
    # Баланс в тыйынах (1 сом = 100 тыйын), может уйти в небольшой минус после звонка.
    # Колонки добавляет app.ensure_wallet_columns в начале старта.
    wallet_balance = Column(Integer, default=0, server_default="0", nullable=False)
    wallet_bonus_granted = Column(Boolean, default=False, server_default="false", nullable=False)

    # Профиль бизнеса и работа владельца платформы с клиентом (ветка 1811-niche-admin-speed).
    # Колонки добавляет app.ensure_user_profile_columns() в самом начале старта, в каждом воркере:
    # строку users ORM выбирает в каждом запросе с авторизацией.
    phone = Column(String(32), nullable=True, index=True)            # контактный телефон, E.164 (+996…)
    business_niche = Column(String(40), nullable=True, index=True)   # ключ ниши (services/niche_presets.py)
    business_niche_other = Column(String(120), nullable=True)        # «Другое»: сфера своими словами
    onboarded_at = Column(DateTime(timezone=True), nullable=True)    # прошёл экран «Чем занимается ваш бизнес?»
    business_profile = Column(JSONB, nullable=True)                  # ответы на вопросы ниши, модули (services/business_profile.py)
    # Мини-CRM админа по клиентам платформы: new | contacted | setup | paying | churned
    admin_status = Column(String(20), nullable=True, index=True)
    admin_note = Column(Text, nullable=True)                         # последняя заметка (полная лента — admin_audit_log)
    admin_next_contact_at = Column(DateTime(timezone=True), nullable=True)
    signup_notified_at = Column(DateTime(timezone=True), nullable=True)  # админу ушло сообщение о регистрации

    # Отношения
    assistants = relationship("AssistantConfig", back_populates="user", cascade="all, delete-orphan")
    gemini_assistants = relationship("GeminiAssistantConfig", back_populates="user", cascade="all, delete-orphan")
    grok_assistants = relationship("GrokAssistantConfig", back_populates="user", cascade="all, delete-orphan")  # ✅ v2.9
    cartesia_assistants = relationship("CartesiaAssistantConfig", back_populates="user", cascade="all, delete-orphan")  # ✅ v4.0
    fish_assistants = relationship("FishAssistantConfig", back_populates="user", cascade="all, delete-orphan")  # ✅ Fish Audio TTS
    yandex_assistants = relationship("YandexAssistantConfig", back_populates="user", cascade="all, delete-orphan")  # ✅ Yandex SpeechKit Realtime
    translate_assistants = relationship("TranslateAssistantConfig", back_populates="user", cascade="all, delete-orphan")  # ✅ v1.0
    files = relationship("File", back_populates="user", cascade="all, delete-orphan")
    subscription_plan_rel = relationship("SubscriptionPlan", foreign_keys=[subscription_plan_id])
    eleven_assistants = relationship("ElevenAssistantConfig", back_populates="user", cascade="all, delete-orphan")  # OpenAI text + ElevenLabs TTS
   
    def __repr__(self):
        """Строковое представление пользователя"""
        return f"<User {self.email}>"
    
    @property
    def full_name(self):
        """Получить полное имя пользователя"""
        parts = []
        if self.first_name:
            parts.append(self.first_name)
        if self.last_name:
            parts.append(self.last_name)
        return " ".join(parts) if parts else None
    
    def to_dict(self):
        """Преобразовать в словарь, исключая конфиденциальные поля"""
        data = super().to_dict()
        # Удаляем конфиденциальные данные
        data.pop("password_hash", None)
        data.pop("openai_api_key", None)
        data.pop("elevenlabs_api_key", None)
        data.pop("gemini_api_key", None)
        data.pop("grok_api_key", None)           # ✅ v2.9: Скрываем Grok API key
        data.pop("cartesia_api_key", None)       # ✅ v4.0: Скрываем Cartesia API key
        data.pop("fish_api_key", None)           # ✅ Fish: Скрываем Fish Audio API key
        data.pop("openrouter_api_key", None)     # ✅ Cascade: Скрываем OpenRouter API key
        data.pop("yandex_api_key", None)         # ✅ Yandex: Скрываем Yandex Cloud API key
        data.pop("voximplant_api_key", None)
        data.pop("telegram_bot_token", None)     # ✅ v3.9: Скрываем Telegram токен
        data.pop("webhook_url", None)            # ✅ v4.0: Скрываем webhook URL из публичных ответов
        data.pop("google_sheets_token", None)
        data.pop("api_key_hash", None)           # ✅ Персональный API-ключ: скрываем хэш

        # Преобразуем UUID в строку для сериализации JSON
        if isinstance(data.get("id"), uuid.UUID):
            data["id"] = str(data["id"])
        if isinstance(data.get("subscription_plan_id"), uuid.UUID):
            data["subscription_plan_id"] = str(data["subscription_plan_id"])
            
        return data
    
    def has_api_key(self):
        """Проверить, настроен ли ключ OpenAI API у пользователя"""
        return bool(self.openai_api_key)
    
    def has_elevenlabs_api_key(self):
        """Проверить, настроен ли ключ ElevenLabs API у пользователя"""
        return bool(self.elevenlabs_api_key)
    
    def has_gemini_api_key(self):
        """Проверить, настроен ли ключ Gemini API у пользователя"""
        return bool(self.gemini_api_key)
    
    def has_grok_api_key(self):
        """✅ v2.9: Проверить, настроен ли ключ xAI Grok API у пользователя"""
        return bool(self.grok_api_key)

    def has_cartesia_api_key(self):
        """✅ v4.0: Проверить, настроен ли ключ Cartesia API у пользователя"""
        return bool(self.cartesia_api_key)
    
    def has_yandex_api_key(self):
        """✅ Yandex: Проверить, настроен ли ключ Yandex Cloud API у пользователя"""
        return bool(self.yandex_api_key)

    def has_fish_api_key(self):
        """✅ Fish: Проверить, настроен ли ключ Fish Audio API у пользователя"""
        return bool(self.fish_api_key)

    def has_voximplant_config(self):
        """✅ v2.8: Проверить, настроены ли данные Voximplant"""
        return bool(
            self.voximplant_account_id and 
            self.voximplant_api_key and 
            self.voximplant_rule_id and 
            self.voximplant_caller_id
        )
    
    def get_voximplant_config(self):
        """✅ v2.8: Получить настройки Voximplant"""
        if not self.has_voximplant_config():
            return None
        
        return {
            "account_id": self.voximplant_account_id,
            "api_key": self.voximplant_api_key,
            "rule_id": self.voximplant_rule_id,
            "caller_id": self.voximplant_caller_id
        }
    
    def has_telegram_config(self):
        """✅ НОВОЕ v3.9: Проверить, настроены ли данные Telegram"""
        return bool(self.telegram_bot_token and self.telegram_chat_id)
    
    def get_telegram_config(self):
        """✅ НОВОЕ v3.9: Получить настройки Telegram"""
        if not self.has_telegram_config():
            return None
        
        return {
            "bot_token": self.telegram_bot_token,
            "chat_id": self.telegram_chat_id
        }

    def has_webhook_config(self):
        """✅ НОВОЕ v4.0: Проверить, настроен ли webhook URL"""
        return bool(self.webhook_url and self.webhook_enabled)

    def get_webhook_config(self):
        """✅ НОВОЕ v4.0: Получить настройки webhook"""
        if not self.has_webhook_config():
            return None
        return {
            "url": self.webhook_url,
            "enabled": self.webhook_enabled
        }

    def has_active_subscription(self):
        """Проверить, активна ли подписка пользователя"""
        if self.is_admin:
            return True
            
        from datetime import datetime
        if self.subscription_end_date and self.subscription_end_date > datetime.now():
            return True
            
        return False
    
    # ========================================================================
    # ✅ Хелперы подписки `agent` (система кредитов оркестратора)
    # ========================================================================

    # Доступ к АВТОНОМНОМУ агенту-оркестратору (режим full, модель v3.2, 06.11.2026):
    #   • тариф `profi` (только оплаченный — пробного периода у Profi нет);
    #   • legacy-тариф `agent` (обратная совместимость);
    #   • админ.
    # Пробный период (3 дня: базовый триал free/referral_trial или окно agent_trial_started_at)
    # даёт только уровень тарифа Старт — режим reactive (см. agent_mode).
    AGENT_TRIAL_DAYS = 3
    # Салоны (Voksy Beauty) пробуют 7 дней, остальные ниши — 3 (решение владельца 02.12.2026).
    BEAUTY_TRIAL_DAYS = 7

    def trial_days(self) -> int:
        """Длина пробного периода этого клиента: салон (ниша Beauty) — 7 дней, остальные — 3."""
        try:
            from backend.services.plan_catalog import is_beauty_niche
            if is_beauty_niche(getattr(self, "business_niche", None)):
                return self.BEAUTY_TRIAL_DAYS
        except Exception:
            pass
        return self.AGENT_TRIAL_DAYS

    def is_agent_plan(self) -> bool:
        """True если текущий тариф пользователя — legacy-тариф `agent`."""
        try:
            plan = self.subscription_plan_rel
            return bool(plan and plan.code == "agent")
        except Exception:
            return False

    def is_profi_plan(self) -> bool:
        """True если активный (не истёкший) тариф — `profi`."""
        try:
            plan = self.subscription_plan_rel
            if not (plan and plan.code == "profi"):
                return False
            if not self.subscription_end_date:
                return False
            from datetime import datetime, timezone
            end = self.subscription_end_date
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            return end > datetime.now(timezone.utc)
        except Exception:
            return False

    def agent_trial_active(self) -> bool:
        """True пока идёт 3-дневный тестовый период агента."""
        if not self.agent_trial_started_at:
            return False
        from datetime import datetime, timezone, timedelta
        started = self.agent_trial_started_at
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) < started + timedelta(days=self.trial_days())

    def base_trial_active(self) -> bool:
        """Идёт бесплатный пробный период кабинета (план free / referral_trial, срок не истёк)."""
        try:
            plan = self.subscription_plan_rel
            if not (plan and plan.code in ("free", "referral_trial")):
                return False
            if not self.subscription_end_date:
                return False
            from datetime import datetime, timezone
            end = self.subscription_end_date
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            return end > datetime.now(timezone.utc)
        except Exception:
            return False

    def start_trial_active(self) -> bool:
        """Пробный период уровня Старт: базовый триал или 3-дневное окно бота."""
        return self.base_trial_active() or self.agent_trial_active()

    def _legacy_agent_plan_active(self) -> bool:
        """Legacy: активная (не истёкшая) подписка на старый тариф `agent`."""
        if not self.is_agent_plan() or not self.subscription_end_date:
            return False
        from datetime import datetime, timezone
        end = self.subscription_end_date
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        return end > datetime.now(timezone.utc)

    def has_agent_access(self) -> bool:
        """
        Доступ к АВТОНОМНОМУ агенту (сам звонит, задачи, рассылки): profi ИЛИ
        legacy-тариф agent ИЛИ админ. Пробный период сюда больше не входит (06.11.2026:
        Profi только после оплаты). Ручная блокировка перекрывает всё.
        """
        if self.agent_subscription_blocked:
            return False
        if self.is_admin:
            return True
        if self.is_profi_plan():
            return True
        if self._beauty_full_agent():      # Beauty-тариф с автономным агентом (настройка суперадмина)
            return True
        return self._legacy_agent_plan_active()

    def has_active_agent_subscription(self) -> bool:
        """Алиас has_agent_access (имя сохранено для обратной совместимости)."""
        return self.has_agent_access()

    # ------------------------------------------------------------------
    # Режим «только отвечает» (тариф Старт, ветка 2710-start-tier)
    # ------------------------------------------------------------------
    # full     — автономный агент (trial / profi / legacy agent / админ);
    # reactive — тариф Старт: бот отвечает клиентам в мессенджерах и на входящие
    #            звонки, ведёт CRM и аналитику, но сам не пишет и не звонит первым;
    # None     — доступа к агенту нет.

    def is_start_plan(self) -> bool:
        """True если активный (не истёкший) тариф — `start`."""
        try:
            plan = self.subscription_plan_rel
            if not (plan and plan.code == "start"):
                return False
            if not self.subscription_end_date:
                return False
            from datetime import datetime, timezone
            end = self.subscription_end_date
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            return end > datetime.now(timezone.utc)
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Voksy Beauty (ветка 2511-beauty, services/plan_catalog.py)
    # ------------------------------------------------------------------
    # Тариф салона (product="beauty"): бот отвечает и записывает (reactive, как Старт), либо
    # автономный агент, если суперадмин поставил тарифу limits.agent_mode="full".

    def beauty_plan(self):
        """Активный (не истёкший) Beauty-тариф или None."""
        try:
            plan = self.subscription_plan_rel
            if plan is None or (getattr(plan, "product", None) or "voksy") != "beauty":
                return None
            if not self.subscription_end_date:
                return None
            from datetime import datetime, timezone
            end = self.subscription_end_date
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            return plan if end > datetime.now(timezone.utc) else None
        except Exception:
            return None

    def is_beauty_plan(self) -> bool:
        return self.beauty_plan() is not None

    def _beauty_full_agent(self) -> bool:
        plan = self.beauty_plan()
        if plan is None:
            return False
        limits = plan.limits if isinstance(getattr(plan, "limits", None), dict) else {}
        return limits.get("agent_mode") == "full"

    def agent_mode(self):
        """'full' | 'reactive' | None — см. комментарий выше."""
        if self.agent_subscription_blocked:
            return None
        if self.is_admin:
            return "full"
        if self.has_agent_access():          # оплаченный Profi / legacy agent
            return "full"
        # Оплаченный Старт, Beauty-тариф или пробный период (3 дня, уровень Старта)
        if self.is_start_plan() or self.is_beauty_plan() or self.start_trial_active():
            return "reactive"
        return None

    def has_agent_chat_access(self) -> bool:
        """Агент может отвечать клиентам и вести CRM (full или reactive)."""
        return self.agent_mode() is not None

    def agent_days_remaining(self) -> int:
        """Сколько дней осталось доступа к агенту (триал или profi/agent)."""
        from datetime import datetime, timezone, timedelta
        now = datetime.now(timezone.utc)
        candidates = []
        if self.agent_trial_active() and self.agent_trial_started_at:
            started = self.agent_trial_started_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            candidates.append(started + timedelta(days=self.trial_days()))
        if (self.is_profi_plan() or self._legacy_agent_plan_active() or self.is_start_plan()
                or self.is_beauty_plan() or self.base_trial_active()) and self.subscription_end_date:
            end = self.subscription_end_date
            if end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            candidates.append(end)
        if not candidates:
            return 0
        return max(0, (max(candidates) - now).days)

    def agent_subscription_status(self) -> str:
        """active | trial | expired | none"""
        if self.has_agent_access():
            return "active"
        if self.agent_mode() == "reactive":
            # «trial» — доступ держится только на пробном периоде (уровень Старта)
            return "active" if (self.is_start_plan() or self.is_beauty_plan()) else "trial"
        if self.agent_trial_used:
            return "expired"
        return "none"

    def days_until_subscription_end(self) -> int:
        if not self.subscription_end_date:
            return 0
        from datetime import datetime, timezone
        end = self.subscription_end_date
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        delta = end - datetime.now(timezone.utc)
        return max(0, delta.days)

    # ========================================================================
    # ✅ Хелперы кредитов каскад-ассистентов (независимы от подписки agent)
    # ========================================================================

    def has_cascade_credits(self) -> bool:
        """True если на балансе каскада есть кредиты (>0)."""
        return (self.cascade_credits_balance or 0) > 0

    def is_email_verified(self):
        """Проверить, подтверждён ли email пользователя"""
        return self.email_verified
    
    def needs_email_verification(self):
        """Проверить, требуется ли верификация email"""
        return not self.email_verified
    
    def get_available_providers(self):
        """✅ v2.9: Получить список доступных AI провайдеров"""
        providers = []
        
        if self.openai_api_key:
            providers.append("openai")
        if self.gemini_api_key:
            providers.append("gemini")
        if self.grok_api_key:
            providers.append("grok")
        if self.elevenlabs_api_key:
            providers.append("elevenlabs")
        if self.cartesia_api_key:
            providers.append("cartesia")
        if self.openrouter_api_key:
            providers.append("openrouter")
        if self.yandex_api_key:
            providers.append("yandex")
        if self.fish_api_key:
            providers.append("fish")

        return providers



def normalize_email(email) -> str:
    """Email для хранения и поиска: без пробелов по краям, строчными буквами."""
    return str(email or "").strip().lower()


def find_user_by_email(db, email):
    """
    Пользователь по email БЕЗ учёта регистра и пробелов (12.11.2026).

    Телефон пишет первую букву email заглавной («Mirlan…@gmail.com»): регистрация сохраняла как есть,
    вход и сброс пароля искали буква в букву (сброс — строчными) — клиент видел «Неверный email или
    пароль» и не мог даже восстановить пароль. Если в базе есть дубли, отличающиеся регистром, берём
    подтверждённый, иначе самый новый.
    """
    from sqlalchemy import func
    key = normalize_email(email)
    if not key:
        return None
    rows = (db.query(User).filter(func.lower(func.trim(User.email)) == key)
            .order_by(User.created_at.desc()).all())
    if not rows:
        return None
    for u in rows:
        if getattr(u, "email_verified", False):
            return u
    return rows[0]
