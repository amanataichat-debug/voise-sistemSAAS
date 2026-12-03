# backend/models/__init__.py
"""
Database models module for Voksy AI application.
This module contains SQLAlchemy ORM models that represent database tables.
✅ ОБНОВЛЕНО: Добавлена модель EmailVerification для верификации email
✅ ОБНОВЛЕНО: Добавлены модели Gemini Assistant и Gemini Conversation
✅ ОБНОВЛЕНО: Добавлена модель Contact для CRM функциональности
✅ ОБНОВЛЕНО: Добавлена модель ContactNote для ленты заметок
✅ ОБНОВЛЕНО: Добавлены модели Partner для партнерской программы
✅ ОБНОВЛЕНО v3.0: Добавлены модели Voximplant Partner Integration
✅ ОБНОВЛЕНО v3.1: Добавлены модели Grok Assistant для xAI Voice API
"""

from .base import Base, engine, create_tables_with_full_tracking
from .user import User
from .assistant import AssistantConfig
from .conversation import Conversation
from .file import File
from .integration import Integration
from .pinecone_config import PineconeConfig

# ✅ КРИТИЧЕСКИ ВАЖНО: Импортируем новые модели для отслеживания
from .subscription import SubscriptionPlan, SubscriptionLog, PaymentTransaction

# ✅ ДОБАВЛЕНО: Импортируем ElevenLabs модели

from .function_log import FunctionLog

# ✅ НОВОЕ: Импортируем модель для верификации email
from .email_verification import EmailVerification
from .embed_config import EmbedConfig

# ✅ НОВОЕ: Импортируем Gemini модели
from .gemini_assistant import GeminiAssistantConfig, GeminiConversation

# ✅ НОВОЕ v3.1: Импортируем Grok модели для xAI Voice API
from .grok_assistant import GrokAssistantConfig, GrokConversation, GrokVoice

# ✅ НОВОЕ v4.0: Импортируем Cartesia модель для Cartesia TTS
from .cartesia_assistant import CartesiaAssistantConfig

# ✅ НОВОЕ v1.0: Импортируем Translate модели (OpenAI Realtime Translation API)
from .translate_assistant import TranslateAssistantConfig, TranslateConversation

# ✅ НОВОЕ: Импортируем Yandex модели (Yandex SpeechKit Realtime API)
from .yandex_assistant import YandexAssistantConfig, YandexConversation

# ✅ Fish модель (OpenAI Realtime текстом + озвучка Fish Audio) и её журнал диалогов
from .fish_assistant import FishAssistantConfig, FishConversation

# Eleven-ассистент (OpenAI Realtime текстом + озвучка ElevenLabs) и его журнал
from .eleven_assistant import ElevenAssistantConfig, ElevenConversation
from .call_log import CallLog

# ✅ НОВОЕ: Импортируем Contact и ContactNote для CRM
from .contact import Contact, ContactNote

# ✅ НОВОЕ: Импортируем Partner модели для партнерской программы
from .partner import Partner, ReferralRelationship, PartnerCommission
from .task import Task, TaskStatus
from .browser_task import BrowserTask, BrowserTaskStatus

# ✅ НОВОЕ: Agent Mode модель
from .agent_config import AgentConfig
from .agent_contact import AgentContact
from .agent_call import AgentCall
from .agent_connector import AgentConnector

# ✅ НОВОЕ v2.2: Telegram-интеграция агента
from .agent_telegram_chat_history import AgentTelegramChatHistory

# ✅ НОВОЕ: Личный Telegram-аккаунт агента (MTProto, коннектор Telegram)
from .agent_telegram_account import (
    AgentTelegramAccount,
    AgentTelegramDialog,
    AgentTelegramMessage,
)

# ✅ НОВОЕ: Instagram DM агента (коннектор Composio INSTAGRAM)
from .agent_instagram import (
    AgentInstagramConversation,
    AgentInstagramMessage,
)

# ✅ НОВОЕ: WhatsApp агента (Evolution API, infra/whatsapp-gateway/)
from .agent_whatsapp import (
    AgentWhatsAppAccount,
    AgentWhatsAppChat,
    AgentWhatsAppMessage,
)

# ✅ НОВОЕ: файлы агента (библиотека, вложения клиентов, созданные документы)
from .agent_file import AgentFile

# База знаний агента v2 (ветка 1410-kb-v2): вопрос-ответ, секции, каталог,
# документы — в одной таблице; плюс пробелы (о чём спрашивают, а база молчит)
from .agent_knowledge import AgentKnowledgeEntry, AgentKnowledgeGap

# Инбокс (ветка 0411-inbox): прочитанность диалогов, переводы, настройки
from .inbox import InboxReadState, InboxTranslation, InboxSettings

# ✅ НОВОЕ v3.0: Импортируем Voximplant Partner модели
from .voximplant_child import (
    VoximplantChildAccount,
    VoximplantPhoneNumber,
    VoximplantVerificationStatus
)

# ✅ НОВОЕ v3.6: SMS модель для входящих SMS через Voximplant
from .sms_message import SmsMessage

# ✅ НОВОЕ: Система кредитов оркестратора Voksy AI Agent
from .credit_transaction import CreditTransaction, CreditTransactionType
from .credit_package import CreditPackage

# Кошелёк в сомах (минуты голосовых моделей)
from .wallet_transaction import WalletTransaction, WalletTransactionType

# Журнал владельца платформы по клиентам: вход в кабинет, заметки, статусы (админка «Клиенты»)
from .admin_audit import AdminAuditLog

# Онлайн-запись: мастера, записи, страница записи (ветка 1811-niche-admin-speed)
from .booking import BookingResource, Booking, BookingPage, SalonMedia, BookingBlock, BookingRoom, BookingConfirmation

# Сотрудники кабинета: вход по своей почте, права по разделам, место 150 сом/мес (ветка 1811-niche-admin-speed)
from .team import TeamMember, TeamRole

# Заказы магазинов и доставки (ветка 1811-niche-admin-speed)
from .order import Order, OrderSettings
from .salon_manager import ManagerAction, OwnerReport, PushSubscription, WebPushKey
from .webchat import WebChatSession, AgentWebChatMessage
# Журнал действий кабинета: кто что сделал (Voksy Beauty, шаг 1.7)
from .activity import ActivityLog
from .automation import NotificationQueue, AutomationRule
from .review import SalonReview
from .waitlist import WaitlistEntry
# Касса салона: смены администраторов, чеки, строки оплат (Voksy Beauty, шаг 3.1)
from .cashbox import CashShift, CashReceipt, CashPayment
from .payroll import MasterShift, PayrollAdjustment, PayrollPayout

# Доходы и расходы: аренда, зарплаты, материалы (ветка 1811-niche-admin-speed)
from .finance import BusinessExpense

# ✅ Собственная SIP-телефония (шлюз Asterisk + мост, infra/sip-gateway/)
from .sip_gateway import SipPhoneNumber, SipCall, SipCallStatus

# Звонки WhatsApp голосового агента: аккаунты своего шлюза wa-call-1 (infra/wa-call-gateway/)
from .wa_call import AgentWaCallAccount

# Instagram: авто-принятие «Запросов на переписку» (неофициальный вход, instagrapi)
from .ig_requests import AgentIgRequestsAccount

# Export specific models
__all__ = [
    "Base", 
    "engine", 
    "create_tables_with_full_tracking",
    "User", 
    "AssistantConfig", 
    "Conversation", 
    "File",
    "Integration",
    "PineconeConfig",
    # Модели для полного отслеживания подписок
    "SubscriptionPlan",
    "SubscriptionLog", 
    "PaymentTransaction",
    # Eleven-ассистенты
    "ElevenAssistantConfig",
    "ElevenConversation",
    "FunctionLog",
    # ✅ НОВОЕ: Email верификация
    "EmailVerification",
    "EmbedConfig",
    # ✅ НОВОЕ: Gemini модели
    "GeminiAssistantConfig",
    "GeminiConversation",
    # ✅ НОВОЕ v3.1: Grok модели для xAI Voice API
    "GrokAssistantConfig",
    "GrokConversation",
    "GrokVoice",
    # ✅ НОВОЕ v4.0: Cartesia модель
    "CartesiaAssistantConfig",
    # ✅ НОВОЕ v1.0: Translate модели (OpenAI Realtime Translation)
    "TranslateAssistantConfig",
    "TranslateConversation",
    # ✅ НОВОЕ: Yandex модели (Yandex SpeechKit Realtime API)
    "YandexAssistantConfig",
    "YandexConversation",
    # ✅ Fish модель (Fish Audio TTS) и журнал диалогов
    "FishAssistantConfig",
    "FishConversation",
    # ✅ НОВОЕ: CRM модели
    "Contact",
    "ContactNote",
    # ✅ НОВОЕ: Partner модели
    "Partner",
    "ReferralRelationship",
    "PartnerCommission",
    "Task",
    "TaskStatus",
    "BrowserTask",
    "BrowserTaskStatus",
    # ✅ НОВОЕ: Agent Mode
    "AgentConfig",
    "AgentContact",
    "AgentCall",
    "AgentConnector",
    # ✅ НОВОЕ v2.2: Telegram-интеграция агента
    "AgentTelegramChatHistory",
    # ✅ НОВОЕ: Личный Telegram-аккаунт агента
    "AgentTelegramAccount",
    "AgentTelegramDialog",
    "AgentTelegramMessage",
    # ✅ НОВОЕ v3.0: Voximplant Partner модели
    "VoximplantChildAccount",
    "VoximplantPhoneNumber",
    "VoximplantVerificationStatus",
    # ✅ НОВОЕ v3.6: SMS модель
    "SmsMessage",
    # ✅ НОВОЕ: Система кредитов оркестратора
    "CreditTransaction",
    "CreditTransactionType",
    "WalletTransaction",
    "WalletTransactionType",
    "AdminAuditLog",
    "BookingResource",
    "Booking",
    "BookingPage",
    "CreditPackage",
    "SipPhoneNumber",
    "SipCall",
    "SipCallStatus",
]
