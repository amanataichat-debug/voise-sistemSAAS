# backend/models/eleven_assistant.py
"""
Eleven-ассистент — «половинный каскад» на серверных ключах (как Fish):

    клиент (виджет / SIP-шлюз через HandlerSocket)
        │  PCM16 24 кГц, протокол виджета
        ▼
    backend/websockets/handler_eleven.py
        ├── OpenAI Realtime (gpt-realtime-2, output_modalities=["text"]):
        │     распознаёт речь, детектирует конец реплики, ведёт диалог, зовёт функции
        └── ElevenLabs Text-to-Dialogue WebSocket (eleven_v3_conversational / eleven_v3):
              озвучивает текст модели голосом voice_id → PCM16 24 кГц клиенту

Ключи серверные: settings.OPENAI_API_KEY (диалог) и settings.ELEVENLABS_API_KEY
(синтез). Пользовательские ключи не используются.

Язык по умолчанию — кыргызский (ky): у ElevenLabs его умеет только семейство
Eleven v3, поэтому другие модели синтеза здесь не предлагаются. Телефония и
виджет проходят через один хендлер; диалоги пишутся в eleven_conversations
(у conversations FK на assistant_configs).
"""

import uuid

from sqlalchemy import Column, String, Boolean, ForeignKey, DateTime, JSON, func, Float, Integer, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from backend.models.base import Base

# Модели синтеза ElevenLabs, которые умеют кыргызский и работают по
# Text-to-Dialogue WebSocket. Цены — прайс ElevenLabs API (сентябрь 2026).
ELEVEN_TTS_MODELS = [
    {
        "id": "eleven_v3_conversational",
        "title": "Voksy Voice Fast",  # под капотом ElevenLabs eleven_v3_conversational
        "description": "Для живого диалога: первый звук ≈ 280 мс. Один голос на соединение.",
        "price": "$0.05 за 1000 символов",
        "price_per_1k_chars_usd": 0.05,
    },
    {
        "id": "eleven_v3",
        "title": "Voksy Voice HD",  # под капотом ElevenLabs eleven_v3
        "description": "Максимальное качество и выразительность, задержка выше.",
        "price": "$0.10 за 1000 символов",
        "price_per_1k_chars_usd": 0.10,
    },
]
ELEVEN_TTS_MODEL_IDS = [m["id"] for m in ELEVEN_TTS_MODELS]
DEFAULT_ELEVEN_TTS_MODEL = "eleven_v3_conversational"

# Языки, которые предлагаем в карточке (все есть у Eleven v3). Код — ISO 639-1,
# он же уходит в language_code ElevenLabs и в инструкцию диалоговой модели.
ELEVEN_LANGUAGES = [
    {"code": "ky", "title": "Кыргызский"},
    {"code": "ru", "title": "Русский"},
    {"code": "kk", "title": "Казахский"},
    {"code": "uz", "title": "Узбекский"},
    {"code": "en", "title": "Английский"},
    {"code": "tr", "title": "Турецкий"},
]
DEFAULT_ELEVEN_LANGUAGE = "ky"

# Стабильность голоса у v3 дискретная: 0 — Creative (эмоциональнее), 0.5 — Natural, 1 — Robust.
ELEVEN_STABILITY_LEVELS = [
    {"value": 0.0, "title": "Creative — эмоциональнее, интонация «гуляет»"},
    {"value": 0.5, "title": "Natural — естественно (рекомендуется)"},
    {"value": 1.0, "title": "Robust — ровно и предсказуемо"},
]
DEFAULT_ELEVEN_STABILITY = 0.5

# Модель OpenAI Realtime, которая ведёт диалог и транскрибирует речь (как у Fish).
DEFAULT_ELEVEN_LLM_MODEL = "gpt-realtime-2"
ELEVEN_LLM_MODELS = ["gpt-realtime-2", "gpt-realtime-2.1-mini"]

# Движок голоса карточки: ElevenLabs (каскад ASR → текстовая модель → синтез ElevenLabs,
# handler_eleven.py) или OpenAI GPT-Live (gpt-live-1, full-duplex «речь → речь», handler_live.py).
# Промпт, приветствие, функции, база знаний, номера и диалоги у обоих общие.
VOICE_ENGINE_ELEVEN = "eleven"
VOICE_ENGINE_GPT_LIVE = "gpt_live"
VOICE_ENGINE_GEMINI_LIVE = "gemini_live"
# Голоса Gemini Live (prebuilt voices); для движка gemini_live имя голоса лежит в колонке live_voice.
# Все 30 готовых голосов Google: Live-модели с нативным звуком принимают любой голос TTS (документация Live API,
# «Change voice and language»). До 30.11.2026 были открыты только первые 10. Порядок: прежние — первыми.
GEMINI_LIVE_VOICES = ["Aoede", "Kore", "Leda", "Zephyr", "Puck", "Charon", "Fenrir", "Orus", "Callirrhoe", "Sulafat",
                      "Autonoe", "Despina", "Erinome", "Laomedeia", "Achernar", "Gacrux", "Pulcherrima", "Vindemiatrix",
                      "Enceladus", "Iapetus", "Umbriel", "Algieba", "Algenib", "Rasalgethi", "Alnilam", "Schedar",
                      "Achird", "Zubenelgenubi", "Sadachbia", "Sadaltager"]
# Пол и подача по коротким описаниям Google — подпись в выборе голоса (кабинет, Старт, голосовой помощник)
GEMINI_LIVE_VOICE_LABELS = {
    "Aoede": "жен., лёгкий, мягкий", "Kore": "жен., уверенный, ровный", "Leda": "жен., молодой, лёгкий",
    "Zephyr": "жен., яркий, живой", "Callirrhoe": "жен., спокойный", "Sulafat": "жен., тёплый, приятный",
    "Autonoe": "жен., светлый, приветливый", "Despina": "жен., плавный", "Erinome": "жен., ясный, чистый",
    "Laomedeia": "жен., позитивный, бодрый", "Achernar": "жен., нежный, мягкий", "Gacrux": "жен., зрелый, насыщенный",
    "Pulcherrima": "жен., выразительный", "Vindemiatrix": "жен., мягкий, деликатный",
    "Puck": "муж., бодрый", "Charon": "муж., информативный, чёткий", "Fenrir": "муж., энергичный",
    "Orus": "муж., деловой", "Enceladus": "муж., мягкий, с придыханием", "Iapetus": "муж., чёткий, ясный",
    "Umbriel": "муж., спокойный", "Algieba": "муж., ровный", "Algenib": "муж., низкий, с хрипотцой",
    "Rasalgethi": "муж., внятный", "Alnilam": "муж., твёрдый, уверенный", "Schedar": "муж., ровный, спокойный",
    "Achird": "муж., дружелюбный, тёплый", "Zubenelgenubi": "муж., непринуждённый", "Sadachbia": "муж., живой",
    "Sadaltager": "муж., уверенный, знающий",
}
GEMINI_LIVE_DEFAULT_VOICE = "Aoede"
# Движки «речь в речь»: слушают и говорят сами, без каскада ASR → текст → TTS.
LIVE_VOICE_ENGINES = ("gpt_live", "gemini_live")
VOICE_ENGINES = [
    # title — то, что видит клиент (white-label, backend/utils/white_label.py): провайдеров не называем.
    {"id": VOICE_ENGINE_ELEVEN, "title": "Voksy Voice",
     "description": "Слышит клиента, думает и отвечает живым голосом. Лучший кыргызский голос."},
    {"id": VOICE_ENGINE_GPT_LIVE, "title": "Voksy Live",
     "description": "Речь в речь: слушает и говорит одновременно, сам обрабатывает перебивания."},
    {"id": VOICE_ENGINE_GEMINI_LIVE, "title": "Voksy Live Go",
     "description": "Речь в речь: слушает и говорит одновременно, перебивания обрабатывает сам. Кыргызский — на проверке."},
]
VOICE_ENGINE_IDS = [e["id"] for e in VOICE_ENGINES]
# Новые карточки и агенты — на Voksy Live (решение владельца 28.11.2026): у клиентов на каскаде Voksy Voice голос
# звучал хуже, чем у Анри на GPT-Live, а все доработки голоса делались для GPT-Live. Цена минуты та же.
# Существующие карточки не трогаем; server_default колонки в базе остаётся «eleven» — новые строки ORM пишет сам.
DEFAULT_VOICE_ENGINE = VOICE_ENGINE_GPT_LIVE

DEFAULT_ELEVEN_GREETING = "Саламатсызбы! Мен сизге кантип жардам бере алам?"
ELEVEN_SAMPLE_RATE = 24000  # частота выхода браузерных хендлеров


class ElevenAssistantConfig(Base):
    """
    Конфигурация Eleven-ассистента (OpenAI Realtime текстом + озвучка ElevenLabs).
    Обслуживается хендлером backend/websockets/handler_eleven.py
    (маршрут /ws/eleven/{assistant_id}; по телефону — через SIP-шлюз).
    """
    __tablename__ = "eleven_assistant_configs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=True)
    name = Column(String(255), nullable=False)
    description = Column(String(500), nullable=True)
    system_prompt = Column(Text, nullable=True)

    # Голос ElevenLabs (voice_id из аккаунта; библиотечный голос сначала добавляется в аккаунт)
    voice_id = Column(String(255), nullable=True)
    voice_name = Column(String(255), nullable=True)
    tts_model = Column(String(50), default=DEFAULT_ELEVEN_TTS_MODEL, nullable=False)
    stability = Column(Float, default=DEFAULT_ELEVEN_STABILITY, nullable=True)

    # Движок голоса: "eleven" | "gpt_live" | "gemini_live"; live_voice — голос GPT-Live (marin, cedar, …)
    # или Gemini Live (Aoede, Kore, …) в зависимости от движка
    voice_engine = Column(String(20), default=DEFAULT_VOICE_ENGINE, server_default=VOICE_ENGINE_ELEVEN, nullable=False)
    live_voice = Column(String(50), nullable=True)

    # LLM settings (OpenAI Realtime на серверном ключе). В карточке не показывается: в режиме ASR
    # «мозг» задаётся ELEVEN_TEXT_LLM_* на сервере
    llm_model = Column(String(100), default=DEFAULT_ELEVEN_LLM_MODEL, nullable=False)
    language = Column(String(10), default=DEFAULT_ELEVEN_LANGUAGE, nullable=False)

    greeting_message = Column(String(500), nullable=True, default=DEFAULT_ELEVEN_GREETING)
    google_sheet_id = Column(String(255), nullable=True)
    functions = Column(JSON, nullable=True)

    is_active = Column(Boolean, default=True, nullable=False)
    created_at = Column(DateTime, default=func.now(), nullable=False)
    updated_at = Column(DateTime, default=func.now(), onupdate=func.now(), nullable=False)

    user = relationship("User", back_populates="eleven_assistants")
    conversations = relationship(
        "ElevenConversation", back_populates="assistant", cascade="all, delete-orphan"
    )

    def __repr__(self):
        return f"<ElevenAssistantConfig(id={self.id}, name='{self.name}', voice='{self.voice_id}')>"

    def to_dict(self):
        return {
            "id": str(self.id),
            "user_id": str(self.user_id) if self.user_id else None,
            "name": self.name,
            "description": self.description,
            "system_prompt": self.system_prompt,
            "voice_id": self.voice_id,
            "voice_name": self.voice_name,
            "tts_model": self.tts_model,
            "stability": self.stability,
            "voice_engine": self.voice_engine or DEFAULT_VOICE_ENGINE,
            "live_voice": self.live_voice,
            "llm_model": self.llm_model,
            "language": self.language,
            "greeting_message": self.greeting_message,
            "google_sheet_id": self.google_sheet_id,
            "functions": self.functions,
            "is_active": self.is_active,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }


class ElevenConversation(Base):
    """
    Журнал диалогов Eleven-ассистентов (таблица eleven_conversations).
    Колонки те же, что у fish_conversations: страница «Диалоги» объединяет
    таблицы через UNION ALL, SIP-сервис проставляет номер и направление.
    """
    __tablename__ = "eleven_conversations"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    assistant_id = Column(
        UUID(as_uuid=True),
        ForeignKey("eleven_assistant_configs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    session_id = Column(String, nullable=False, index=True)
    user_message = Column(Text, nullable=True)
    assistant_message = Column(Text, nullable=True)
    caller_number = Column(String, nullable=True)
    call_direction = Column(String(20), nullable=True)
    tokens_used = Column(Integer, default=0, nullable=False)
    created_at = Column(DateTime, default=func.now(), nullable=False)

    assistant = relationship("ElevenAssistantConfig", back_populates="conversations")

    def __repr__(self):
        return f"<ElevenConversation(id={self.id}, assistant_id={self.assistant_id}, session_id='{self.session_id}')>"
