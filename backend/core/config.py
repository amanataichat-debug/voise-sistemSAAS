# backend/core/config.py

"""
Configuration settings for the WellcomeAI application.
ОБНОВЛЕНО: Добавлены настройки Email для верификации
✅ ОБНОВЛЕНО v3.0: Добавлены настройки Voximplant Partner Integration
✅ ОБНОВЛЕНО v3.3: Добавлены настройки Cloudflare R2 Storage
"""

import os
from pydantic_settings import BaseSettings
from pydantic import SecretStr, validator
from typing import Optional
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

class Settings(BaseSettings):
    """Application settings class using Pydantic for validation"""
    
    # Application info
    APP_NAME: str = "WellcomeAI"
    VERSION: str = "1.0.0"
    DEBUG: bool = os.getenv("DEBUG", "False") == "True"
    PRODUCTION: bool = os.getenv("PRODUCTION", "False") == "True"
    
    # Server settings
    PORT: int = int(os.getenv("PORT", "5050"))
    
    # ✅ ИСПРАВЛЕНО: HOST_URL должен быть публично доступным
    HOST_URL: Optional[str] = os.getenv("HOST_URL")

    # ✅ v2.2: Публичный базовый URL (для Telegram webhook и т.п.).
    # По умолчанию совпадает с HOST_URL. Вид: https://voksyai.online
    PUBLIC_BASE_URL: Optional[str] = os.getenv("PUBLIC_BASE_URL") or os.getenv("HOST_URL")

    # ✅ Базовый URL для регистрации Telegram-webhook напрямую на Render,
    # минуя Selectel-прокси (Telegram-серверам прокси не нужен и мешает).
    # Вид: https://new-struktura-voiceai.onrender.com
    TELEGRAM_WEBHOOK_BASE_URL: Optional[str] = os.getenv("TELEGRAM_WEBHOOK_BASE_URL")
    
    # Database settings
    DATABASE_URL: str = os.getenv("DATABASE_URL", "")
    
    # Authentication and security
    JWT_SECRET_KEY: str = os.getenv("JWT_SECRET_KEY", "change-this-in-production")
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60 * 24  # 1 day
    
    # OpenAI settings
    OPENAI_API_KEY: Optional[str] = os.getenv("OPENAI_API_KEY")

    # OpenAI GPT-Live — голосовой транспорт OpenAI-ассистентов (backend/websockets/live_client.py).
    # Работает на ключе владельца ассистента (user.openai_api_key), как и раньше Realtime.
    # Как часто опрашиваются личный Telegram и Instagram агента (ветка 1111-clean-system: было 60 и 90 с —
    # ответ клиенту приходил через 1–1,5 мин). Чаще не ставить: Telegram ограничивает частые подключения.
    TG_POLL_SECONDS: int = int(os.getenv("TG_POLL_SECONDS", "30"))
    IG_POLL_SECONDS: int = int(os.getenv("IG_POLL_SECONDS", "20"))
    # Личный Telegram: постоянное соединение-слушатель (ответ через reply_delay_seconds); 0 — только опрос.
    TG_LISTENER_ENABLED: str = os.getenv("TG_LISTENER_ENABLED", "1")
    LIVE_MODEL: str = os.getenv("LIVE_MODEL", "gpt-live-1.1")  # не открылась на ключе → gpt-live-1
    # Бэкенд-модель делегирования (функции, рассуждения): gpt-5.6-luna — быстрая (ответ ~в 2 раза
    # быстрее), gpt-5.6-terra — медленнее, но «умнее». Живой звонок 17.10.2026: с terra задержка
    # ответа доходила до 11 с и убивала ощущение живого разговора; luna выбрана ради скорости.
    # Голос и произношение задаёт голосовая модель GPT-Live (LIVE_MODEL) — смена бэкенда их НЕ меняет.
    LIVE_DELEGATION_MODEL: str = os.getenv("LIVE_DELEGATION_MODEL", "gpt-6-luna")  # отказ → gpt-5.6-luna
    # Голос по умолчанию, если у ассистента выбран голос, которого нет у GPT-Live
    LIVE_DEFAULT_VOICE: str = os.getenv("LIVE_DEFAULT_VOICE", "cedar")
    # Сколько СИМВОЛОВ промпта ассистента получает голосовой слой (полный промпт идёт бэкенду).
    # Лимит OpenAI — 16 384 ТОКЕНА instructions (docs/openai_gpt_live_audio_reference.md §8.1), а не
    # символов: русский текст — примерно 2,5–3 символа на токен, то есть 16 384 токена ≈ 40 тыс.
    # символов. Прежние 6000, потом 16000 были занижены: на живых звонках 17.10 и 21.10.2026 промпт
    # владельца + история клиента занимали всё место, и база знаний выбрасывалась целиком
    # («агент потерял базу знаний»). 24000 + постоянная подсказка голосу (~8000) ≈ 32 тыс. символов
    # ≈ 11–13 тыс. токенов — с запасом под лимит. Если в Render задана переменная
    # LIVE_VOICE_INSTRUCTIONS_MAX_CHARS со старым значением — удалите её, иначе она перекроет это.
    LIVE_VOICE_INSTRUCTIONS_MAX_CHARS: int = int(os.getenv("LIVE_VOICE_INSTRUCTIONS_MAX_CHARS", "24000"))
    # Автозавершение телефонного звонка после прощания и тишины, если модель сама не вызвала
    # hangup_call (живой звонок 17.10.2026: клиент прощается, а линия висит, пока он не положит трубку).
    # 0 / false — выключить. Только телефон, в виджете не действует.
    LIVE_AUTO_HANGUP: bool = os.getenv("LIVE_AUTO_HANGUP", "1").strip().lower() in ("1", "true", "yes")
    # Пакет скорости бэкенд-делегирования (docs/openai_gpt_live_audio_reference.md, разделы 6.7/8.2):
    # напрямую бьёт по задержке ответа 8-11 с, замеренной на живом звонке 17.10.2026.
    # Пусто = не передавать поле (значение по умолчанию модели). Если OpenAI отклонит значение
    # (error responses_validation_failed в журнале) — очистить соответствующую переменную в Render.
    #   service_tier "priority" = Fast mode (до 2.5× быстрее для GPT-5.6); reasoning.effort пониже
    #   — быстрее «думает»; text.verbosity "low" — короче ответы бэкенда (меньше «лишних слов»);
    #   max_output_tokens — жёсткий потолок длины ответа бэкенда (пусто = без потолка; минимум 16).
    LIVE_DELEGATION_SERVICE_TIER: str = os.getenv("LIVE_DELEGATION_SERVICE_TIER", "priority").strip()
    LIVE_DELEGATION_REASONING_EFFORT: str = os.getenv("LIVE_DELEGATION_REASONING_EFFORT", "low").strip()
    LIVE_DELEGATION_VERBOSITY: str = os.getenv("LIVE_DELEGATION_VERBOSITY", "low").strip()
    LIVE_DELEGATION_MAX_OUTPUT_TOKENS: str = os.getenv("LIVE_DELEGATION_MAX_OUTPUT_TOKENS", "").strip()
    # Несколько независимых функций за один ответ бэкенда (delegation.responses.parallel_tool_calls):
    # "true" / "false"; пусто = не передавать (значение по умолчанию OpenAI)
    LIVE_DELEGATION_PARALLEL_TOOLS: str = os.getenv("LIVE_DELEGATION_PARALLEL_TOOLS", "true").strip().lower()
    # Телефон: звук идёт в GPT-Live как G.711 μ-law 8 кГц (audio/pcmu) — без пересчёта 8 → 24 → 8 кГц.
    # false = как раньше (PCM 24 кГц + ресемплинг в SIP-адаптере)
    LIVE_PHONE_G711: bool = os.getenv("LIVE_PHONE_G711", "true").strip().lower() in ("1", "true", "yes")
    # Телефон, GPT-Live: пока агент говорит (и ~0,8 с после), в модель идёт тишина вместо тихого звука линии —
    # эха собственного голоса (громкая связь), шума улицы, кашля. Громкая речь клиента проходит сразу, так что
    # перебить агента можно. 07.11.2026: тестеры жаловались «шумный, перебивает, сбивается и начинает заново».
    # false — выключить (звук линии идёт в модель всегда, как раньше).
    LIVE_PHONE_ECHO_GATE: bool = os.getenv("LIVE_PHONE_ECHO_GATE", "true").strip().lower() in ("1", "true", "yes")
    # Телефон, GPT-Live: клиент заговорил поверх агента по-настоящему (дольше ~0,65 с, не «ага») — код сам
    # перестаёт пускать звук агента в линию, сбрасывает очередь моста и велит модели слушать (barge_in.py).
    # Звонок f9b4a269 (25.11.2026): «клиент говорит — агент продолжает своё». false — только промпт, как раньше.
    LIVE_PHONE_BARGE_IN: bool = os.getenv("LIVE_PHONE_BARGE_IN", "true").strip().lower() in ("1", "true", "yes")
    # Native Decisions: триггер по речи клиента (session.triggers) — намерение и настроение на лету.
    # LIVE_AMD_HANGUP — класть трубку, если на исходящем ответил автоответчик
    # (false = только запись в журнал звонка, для проверки на тестах)
    LIVE_DECISION_TRIGGERS: bool = os.getenv("LIVE_DECISION_TRIGGERS", "true").strip().lower() in ("1", "true", "yes")
    LIVE_AMD_HANGUP: bool = os.getenv("LIVE_AMD_HANGUP", "false").strip().lower() in ("1", "true", "yes")
    # Звук ассистента в телефонную линию (SIP-адаптер, все движки). Запись звонка 27.10.2026: голос агента
    # на ~10 дБ громче клиента (активный уровень −24 dBFS при норме линии ≈ −26…−28) и 17 % энергии ниже
    # 150 Гц — на громкой связи телефона это «бубнит» и звучит как через динамик. Срез НЧ (Гц, 0 = выкл.)
    # и усиление (дБ, отрицательное = тише) + мягкий ограничитель пиков.
    # Приветствие звонка по времени суток Бишкека и по имени клиента из CRM («Добрый вечер, Айбек! …»):
    # меняется только начальное «Здравствуйте» / «Саламатсызбы» фразы владельца. false = фраза как есть.
    SIP_GREETING_PERSONALIZE: bool = os.getenv("SIP_GREETING_PERSONALIZE", "true").strip().lower() in ("1", "true", "yes")
    SIP_OUT_HIGHPASS_HZ: int = int(os.getenv("SIP_OUT_HIGHPASS_HZ", "200") or 0)
    SIP_OUT_GAIN_DB: float = float(os.getenv("SIP_OUT_GAIN_DB", "-3") or 0)

    # ✅ v3.0: OpenRouter — системный ключ для оркестратора Voksy AI Agent
    OPENROUTER_API_KEY: Optional[str] = os.getenv("OPENROUTER_API_KEY")

    # STT (speech-to-text) — распознавание голосовых в веб-чате и Telegram.
    # Основной провайдер — OpenAI, fallback — OpenRouter (если задан ключ).
    STT_OPENAI_MODEL: str = os.getenv("STT_OPENAI_MODEL", "gpt-4o-mini-transcribe")
    STT_OPENROUTER_MODEL: str = os.getenv("STT_OPENROUTER_MODEL", "openai/gpt-4o-mini-transcribe")
    STT_LANGUAGE: str = os.getenv("STT_LANGUAGE", "ru")

    # Вложения в переписке агента с клиентами (личный Telegram, Instagram):
    # голосовые/аудио → Whisper (ru + ky), картинки и сканы → OCR/vision-модель
    # OpenRouter, документы → извлечение текста. Обработка списывает кредиты.
    # Whisper не знает кыргызский как язык: язык не фиксируем (автоопределение),
    # подсказка — в AGENT_STT_PROMPT; если Whisper определил язык не из
    # AGENT_STT_LANGUAGES и задан ELEVENLABS_API_KEY — повтор через Scribe (ky есть).
    AGENT_STT_MODEL: str = os.getenv("AGENT_STT_MODEL", "whisper-1")
    AGENT_STT_LANGUAGES: str = os.getenv("AGENT_STT_LANGUAGES", "russian,kyrgyz,ru,ky")
    AGENT_STT_PROMPT: str = os.getenv(
        "AGENT_STT_PROMPT",
        "Голосовое сообщение клиента на русском или кыргызском языке. "
        "Кардарлын кыргыз же орус тилиндеги үн билдирүүсү.",
    )
    # Кто распознаёт первым: scribe (ElevenLabs, есть кыргызский; Whisper — запасной)
    # или whisper (прежний порядок). Без ELEVENLABS_API_KEY — всегда Whisper.
    AGENT_STT_PRIMARY: str = os.getenv("AGENT_STT_PRIMARY", "scribe")
    AGENT_STT_SCRIBE_FALLBACK: bool = os.getenv("AGENT_STT_SCRIBE_FALLBACK", "true").lower() == "true"
    AGENT_STT_CREDITS_PER_MINUTE: int = int(os.getenv("AGENT_STT_CREDITS_PER_MINUTE", "15"))
    AGENT_VISION_MODEL: str = os.getenv("AGENT_VISION_MODEL", "google/gemini-3.5-flash")
    # Голосовые ответы агента в мессенджерах (ElevenLabs, services/agent_voice_service.py):
    # модель синтеза, лимит текста одного голосового, цена синтеза в USD за 1000 символов
    # (переводится в кредиты агента по курсу оркестратора).
    AGENT_VOICE_TTS_MODEL: str = os.getenv("AGENT_VOICE_TTS_MODEL", "eleven_v3")
    AGENT_VOICE_MAX_CHARS: int = int(os.getenv("AGENT_VOICE_MAX_CHARS", "600"))
    AGENT_VOICE_USD_PER_1K_CHARS: float = float(os.getenv("AGENT_VOICE_USD_PER_1K_CHARS", "0.10"))
    # Второй движок голосовых — OpenAI Speech голосами GPT-Live (серверный OPENAI_API_KEY).
    # true — голосовые OpenAI наговаривает GPT-Live (gpt-live-1); Speech-модель — запасной вариант.
    AGENT_VOICE_OPENAI_USE_LIVE: bool = os.getenv("AGENT_VOICE_OPENAI_USE_LIVE", "true").lower() == "true"
    AGENT_VOICE_OPENAI_TTS_MODEL: str = os.getenv("AGENT_VOICE_OPENAI_TTS_MODEL", "gpt-4o-mini-tts")
    AGENT_VOICE_OPENAI_USD_PER_1K_CHARS: float = float(os.getenv("AGENT_VOICE_OPENAI_USD_PER_1K_CHARS", "0.015"))
    AGENT_VOICE_OPENAI_VOICES: str = os.getenv(
        "AGENT_VOICE_OPENAI_VOICES",
        "marin,cedar,alloy,ash,ballad,coral,echo,fable,nova,onyx,sage,shimmer,verse",
    )

    # Кошелёк в сомах (минуты голосовых моделей). Тариф минуты = себестоимость в USD × наценка / курс.
    # WALLET_KGS_USD_RATE — сколько долларов стоит 1 сом (по данным Twelvedata 0,01143392 → 1 $ ≈ 87,46 сом).
    WALLET_KGS_USD_RATE: float = float(os.getenv("WALLET_KGS_USD_RATE", "0.01143392"))
    WALLET_MARKUP: float = float(os.getenv("WALLET_MARKUP", "1.25"))
    VOICE_COST_USD_PER_MIN_GPT_LIVE: float = float(os.getenv("VOICE_COST_USD_PER_MIN_GPT_LIVE", "0.05"))
    VOICE_COST_USD_PER_MIN_ELEVEN: float = float(os.getenv("VOICE_COST_USD_PER_MIN_ELEVEN", "0.05"))
    # Gemini Live: аудио вход ≈ 0,005 $/мин + выход ≈ 0,018 $/мин (блоги, официальной цены 3.8 не нашли) — с запасом
    VOICE_COST_USD_PER_MIN_GEMINI_LIVE: float = float(os.getenv("VOICE_COST_USD_PER_MIN_GEMINI_LIVE", "0.03"))
    # Минута оператора связи на ИСХОДЯЩЕМ звонке (O!: 1 сом/мин на свои номера), добавляется к цене голоса.
    # Входящие оператор не тарифицирует, на них надбавки нет.
    WALLET_OPERATOR_OUT_SOM_PER_MIN: float = float(os.getenv("WALLET_OPERATOR_OUT_SOM_PER_MIN", "1.0"))
    WALLET_MIN_TOPUP: int = int(os.getenv("WALLET_MIN_TOPUP", "10"))
    WALLET_MAX_TOPUP: int = int(os.getenv("WALLET_MAX_TOPUP", "100000"))
    # Подарка при регистрации больше нет (06.11.2026): на пробном периоде кошелёк пустой,
    # нужным клиентам владелец пополняет вручную в админке. 0 = выключено.
    WALLET_WELCOME_BONUS: int = int(os.getenv("WALLET_WELCOME_BONUS", "0"))
    # Разовый бонус в кошелёк после ПЕРВОЙ оплаты тарифа из WALLET_PAID_BONUS_PLANS (сом)
    WALLET_PAID_BONUS: int = int(os.getenv("WALLET_PAID_BONUS", "150"))
    WALLET_PAID_BONUS_PLANS: str = os.getenv("WALLET_PAID_BONUS_PLANS", "start")
    AGENT_MEDIA_MAX_MB: int = int(os.getenv("AGENT_MEDIA_MAX_MB", "20"))
    AGENT_VOICE_MAX_SECONDS: int = int(os.getenv("AGENT_VOICE_MAX_SECONDS", "600"))
    REALTIME_WS_URL: str = os.getenv(
        "REALTIME_WS_URL", 
        "wss://api.openai.com/v1/realtime?model=gpt-4o-realtime-preview-2024-10-01"
    )
    
    # WebSocket settings
    WS_PING_INTERVAL: int = 20  # seconds
    WS_PING_TIMEOUT: int = 60   # seconds
    WS_CLOSE_TIMEOUT: int = 30  # seconds
    WS_MAX_MSG_SIZE: int = 15 * 1024 * 1024  # 15MB
    MAX_RECONNECT_ATTEMPTS: int = 5
    
    # Audio settings
    DEFAULT_VOICE: str = "alloy"
    AVAILABLE_VOICES: list = ["alloy", "ash", "ballad", "coral", "echo", "sage", "shimmer", "verse", "onyx", "nova", "fable", "marin", "cedar"]
    
    # Path settings
    STATIC_DIR: str = os.path.join(os.getcwd(), "static")
    TEMPLATE_DIR: str = os.path.join(os.getcwd(), "templates")
    
    # CORS Settings
    CORS_ORIGINS: str = os.getenv("CORS_ORIGINS", "*")
    
    # =========================================================================
    # ✅ Finik (finik.kg) — QR-эквайринг, валюта KGS
    # =========================================================================
    FINIK_API_KEY: str = os.getenv("FINIK_API_KEY", "")
    # Прод: https://api.acquiring.averspay.kg, бета: https://beta.api.acquiring.averspay.kg
    FINIK_API_URL: str = os.getenv("FINIK_API_URL", "https://api.acquiring.averspay.kg")
    # Приватный RSA-ключ (содержимое .pem целиком, многострочное)
    FINIK_PRIVATE_PEM: str = os.getenv("FINIK_PRIVATE_PEM", "")
    # ID счёта Finik, куда зачисляются средства
    FINIK_ACCOUNT_ID: str = os.getenv("FINIK_ACCOUNT_ID", "")
    # Публичный ключ Finik для проверки подписи входящих webhook'ов (PEM).
    # Пока не выдан — проверка подписи пропускается с предупреждением в логах.
    FINIK_PUBLIC_KEY: str = os.getenv("FINIK_PUBLIC_KEY", "")
    FINIK_VERIFY_WEBHOOK_SIGNATURE: bool = os.getenv("FINIK_VERIFY_WEBHOOK_SIGNATURE", "True") == "True"

    # Payment settings
    SUBSCRIPTION_DURATION_DAYS: int = 30  # Длительность подписки в днях
    
    # ✅ НОВОЕ: Email settings для верификации
    EMAIL_FROM: str = os.getenv("EMAIL_FROM", "voicyfy@mail.ru")
    EMAIL_HOST: str = os.getenv("EMAIL_HOST", "smtp.mail.ru")
    EMAIL_PORT: int = int(os.getenv("EMAIL_PORT", "465"))
    EMAIL_USERNAME: str = os.getenv("EMAIL_USERNAME", "voicyfy@mail.ru")
    EMAIL_PASSWORD: str = os.getenv("EMAIL_PASSWORD", "")
    EMAIL_USE_SSL: bool = os.getenv("EMAIL_USE_SSL", "True") == "True"
    EMAIL_USE_TLS: bool = os.getenv("EMAIL_USE_TLS", "False") == "True"
    
    # ✅ НОВОЕ: Email verification settings
    VERIFICATION_CODE_LENGTH: int = 6
    VERIFICATION_CODE_EXPIRY_MINUTES: int = 10
    VERIFICATION_MAX_ATTEMPTS: int = 3
    VERIFICATION_RESEND_COOLDOWN_SECONDS: int = 60
    
    # =========================================================================
    # ✅ НОВОЕ v3.0: Voximplant Partner Integration
    # =========================================================================
    
    # Credentials родительского аккаунта (для создания дочерних)
    VOXIMPLANT_PARENT_ACCOUNT_ID: str = os.getenv("VOXIMPLANT_PARENT_ACCOUNT_ID", "")
    VOXIMPLANT_PARENT_API_KEY: str = os.getenv("VOXIMPLANT_PARENT_API_KEY", "")
    
    # ID эталонного аккаунта для клонирования (опционально)
    # Создай его вручную в Voximplant, настрой приложение и сценарии,
    # затем укажи здесь ID для автоматического клонирования
    VOXIMPLANT_TEMPLATE_ACCOUNT_ID: Optional[str] = os.getenv("VOXIMPLANT_TEMPLATE_ACCOUNT_ID")

    # =========================================================================
    # Fish Audio — серверный ключ синтеза речи для Fish-ассистентов
    # (backend/websockets/handler_fish.py). Пользовательские ключи не используются:
    # диалог ведёт OpenAI Realtime на OPENAI_API_KEY, озвучивает Fish на этом ключе.
    FISH_API_KEY: Optional[str] = os.getenv("FISH_API_KEY")

    # ElevenLabs — серверный ключ синтеза речи для Eleven-ассистентов
    # (backend/websockets/handler_eleven.py). Как у Fish: диалог ведёт OpenAI Realtime на
    # OPENAI_API_KEY, озвучивает ElevenLabs (Eleven v3, кыргызский по умолчанию) на этом ключе.
    ELEVENLABS_API_KEY: Optional[str] = os.getenv("ELEVENLABS_API_KEY")
    # Режим «ASR → текст» у Eleven-ассистентов (backend/websockets/scribe_stt_client.py): звук абонента
    # распознаёт ElevenLabs Scribe Realtime (на том же ELEVENLABS_API_KEY), в OpenAI уходит готовая
    # фраза текстом. "false" — прежняя схема (звук напрямую в OpenAI, server VAD + whisper).
    ELEVEN_ASR_ENABLED: bool = os.getenv("ELEVEN_ASR_ENABLED", "true").lower() in ("1", "true", "yes")
    # Пауза конца фразы для VAD Scribe, мс
    ELEVEN_ASR_SILENCE_MS: int = int(os.getenv("ELEVEN_ASR_SILENCE_MS", "500"))
    # Дополнительные языки распознавания (через запятую): люди в Кыргызстане часто переходят на
    # русский посреди фразы, а жёсткий language_code=ky «натягивает» русские слова на кыргызский.
    ELEVEN_ASR_SECONDARY_LANGUAGES: str = os.getenv("ELEVEN_ASR_SECONDARY_LANGUAGES", "ru")
    # Телефон: слать в Scribe родные 8 кГц (pcm_8000), а не пересчитанные в 24 кГц
    # Движок распознавания: "yandex" (SpeechKit v3), "google" (Chirp 3), "openai" (gpt-live-transcribe) или "scribe";
    # при сбое подключения — следующий по списку
    YANDEX_SPEECHKIT_API_KEY: Optional[str] = os.getenv("YANDEX_SPEECHKIT_API_KEY") or os.getenv("YANDEX_API_KEY")
    YANDEX_FOLDER_ID: Optional[str] = os.getenv("YANDEX_FOLDER_ID")
    YANDEX_STT_LANGUAGES: str = os.getenv("YANDEX_STT_LANGUAGES", "ky-KG,ru-RU")
    YANDEX_STT_MODEL: str = os.getenv("YANDEX_STT_MODEL", "general")
    # Google Cloud Speech-to-Text V2, модель Chirp 3 (backend/websockets/google_stt_client.py):
    # ELEVEN_ASR_PROVIDER=google. Ключ — JSON сервисного аккаунта (по умолчанию тот же
    # GOOGLE_SERVICE_ACCOUNT_JSON, что у Google Sheets; нужен включённый Speech-to-Text API и роль
    # Cloud Speech Client) или API-ключ + GOOGLE_SPEECH_PROJECT_ID.
    GOOGLE_SPEECH_CREDENTIALS_JSON: Optional[str] = (os.getenv("GOOGLE_SPEECH_CREDENTIALS_JSON")
                                                     or os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON"))
    GOOGLE_SPEECH_API_KEY: Optional[str] = os.getenv("GOOGLE_SPEECH_API_KEY")
    GOOGLE_SPEECH_PROJECT_ID: Optional[str] = os.getenv("GOOGLE_SPEECH_PROJECT_ID")
    # Регион Chirp 3: eu (ближе к Render Frankfurt) или us; если eu отверг настройки — пробуем us
    GOOGLE_SPEECH_LOCATION: str = os.getenv("GOOGLE_SPEECH_LOCATION", "eu").strip().lower()
    GOOGLE_STT_MODEL: str = os.getenv("GOOGLE_STT_MODEL", "chirp_3")
    GOOGLE_STT_LANGUAGES: str = os.getenv("GOOGLE_STT_LANGUAGES", "ky-KG,ru-RU")
    # Конец фразы: standard | short | supershort (быстрее, но может «обрезать» на паузе)
    GOOGLE_STT_ENDPOINTING: str = os.getenv("GOOGLE_STT_ENDPOINTING", "short").strip().lower()
    GOOGLE_STT_DENOISE: bool = os.getenv("GOOGLE_STT_DENOISE", "true").lower() in ("1", "true", "yes")
    # Словарь (biasing) через запятую: название компании, товары, тарифы — чем короче, тем лучше
    GOOGLE_STT_PHRASES: str = os.getenv("GOOGLE_STT_PHRASES", "")
    # Google отдаёт финал на каждой паузе между предложениями: ждём столько мс после финала,
    # не продолжит ли клиент, и отправляем модели одну реплику
    GOOGLE_STT_COMMIT_HOLD_MS: int = int(os.getenv("GOOGLE_STT_COMMIT_HOLD_MS", "150"))
    ELEVEN_ASR_PROVIDER: str = os.getenv("ELEVEN_ASR_PROVIDER", "yandex").strip().lower()
    ELEVEN_ASR_OPENAI_MODEL: str = os.getenv("ELEVEN_ASR_OPENAI_MODEL", "gpt-live-transcribe")
    # Задержка gpt-live-transcribe: minimal | low | medium | high | xhigh (быстрее ↔ точнее)
    ELEVEN_ASR_OPENAI_DELAY: str = os.getenv("ELEVEN_ASR_OPENAI_DELAY", "low")
    ELEVEN_ASR_PHONE_8K: bool = os.getenv("ELEVEN_ASR_PHONE_8K", "true").lower() in ("1", "true", "yes")
    # «Мозг» Eleven-ассистента в режиме «ASR → текст»: текстовая модель через Chat Completions
    # (backend/websockets/chat_llm_client.py). С 01.10 — DeepSeek V4.1 Flash на OpenRouter (Together);
    # прежний вариант — ELEVEN_TEXT_LLM_PROVIDER=openai + ELEVEN_TEXT_LLM_MODEL=gpt-5.6-luna.
    # Имя с "realtime" (например gpt-realtime-2) — вернуться к OpenAI Realtime в текстовом режиме.
    ELEVEN_TEXT_LLM_MODEL: str = os.getenv("ELEVEN_TEXT_LLM_MODEL", "deepseek/deepseek-v4.1-flash")
    # Где брать «мозг»: openrouter (OPENROUTER_API_KEY, провайдеры по порядку из ELEVEN_TEXT_LLM_ROUTE)
    # или openai (OPENAI_API_KEY, например gpt-5.6-luna). Без OPENROUTER_API_KEY — openai gpt-5.6-luna.
    ELEVEN_TEXT_LLM_PROVIDER: str = os.getenv("ELEVEN_TEXT_LLM_PROVIDER", "openrouter").strip().lower()
    ELEVEN_TEXT_LLM_ROUTE: str = os.getenv("ELEVEN_TEXT_LLM_ROUTE", "together")

    # Google Gemini Live — голосовой транспорт (backend/websockets/gemini_client.py): движок Voksy Live Go карточек,
    # голосовой помощник владельца, демо-бот. С 03.12.2026 — Gemini 4 Live (не открылась на ключе → gemini-3.8-live).
    # Старые Gemini-ассистенты (не карточки) остаются на gemini-3.8-live. Рассуждения 4 Live — GEMINI_4_THINKING_LEVEL.
    GEMINI_LIVE_MODEL: str = os.getenv("GEMINI_LIVE_MODEL", "gemini-4-live")
    # Серверный ключ Google AI Studio: карточки ElevenLabs с движком «Gemini Live» говорят на нём
    # (если ключа нет — берётся gemini_api_key владельца)
    GEMINI_API_KEY: str = os.getenv("GEMINI_API_KEY", "")
    # Как модель озвучивает результат асинхронной функции: WHEN_IDLE (договорить, потом озвучить),
    # INTERRUPT (сразу) или SILENT (молча учесть)
    GEMINI_TOOL_SCHEDULING: str = os.getenv("GEMINI_TOOL_SCHEDULING", "WHEN_IDLE")

    # Собственная SIP-телефония (шлюз Asterisk + мост, infra/sip-gateway/)
    # =========================================================================
    # Токен, по которому мост на VPS подключается к /ws/sip-gateway/control и /ws/sip/{call_id}.
    # Должен совпадать с GATEWAY_TOKEN из /etc/voksy-bridge/bridge.env на шлюзе.
    SIP_GATEWAY_TOKEN: Optional[str] = os.getenv("SIP_GATEWAY_TOKEN")
    # Имя шлюза по умолчанию для новых номеров/звонков (gateway_id моста)
    SIP_GATEWAY_DEFAULT_ID: str = os.getenv("SIP_GATEWAY_DEFAULT_ID", "sip-gw-1")
    # Звонки WhatsApp голосового агента: свой шлюз wa-call-1 (infra/wa-call-gateway/, docs/tz_whatsapp_calls.md).
    # Токен шлюза — отдельный от SIP: GATEWAY_TOKEN из /etc/voksy-wa-call/gateway.env на VPS.
    WA_CALL_GATEWAY_TOKEN: Optional[str] = os.getenv("WA_CALL_GATEWAY_TOKEN")
    WA_CALL_GATEWAY_DEFAULT_ID: str = os.getenv("WA_CALL_GATEWAY_DEFAULT_ID", "wa-call-1")
    # Выключатель (по умолчанию выключено) и список владельцев на пробе: id через запятую,
    # пусто при WA_CALLS_ENABLED=1 — всем (этап 3).
    WA_CALLS_ENABLED: bool = os.getenv("WA_CALLS_ENABLED", "0").strip().lower() in ("1", "true", "yes")
    WA_CALLS_USERS: str = os.getenv("WA_CALLS_USERS", "")
    # Тарифы, на которых владелец сам подключает звонки WhatsApp в кабинете (коды subscription_plans).
    # Входящие — всем из списка; исходящие — только режиму full (Profi, Beauty Pro, legacy agent).
    WA_CALLS_PLANS: str = os.getenv("WA_CALLS_PLANS", "start,profi,agent,beauty_ai,beauty_pro")
    # Лимиты исходящих против блокировки номера: в сутки (по умолчанию для нового аккаунта) и в час
    WA_CALLS_DAILY_OUTBOUND: int = int(os.getenv("WA_CALLS_DAILY_OUTBOUND", "20") or 20)
    WA_CALLS_HOURLY_OUTBOUND: int = int(os.getenv("WA_CALLS_HOURLY_OUTBOUND", "6") or 6)

    # Входящий с незнакомого номера на номер агента: за сколько часов показать
    # голосовому агенту недавних клиентов (вдруг это кто-то из них с другого номера).
    INBOUND_RECENT_CONTACTS_HOURS: int = int(os.getenv("INBOUND_RECENT_CONTACTS_HOURS", "72"))

    # WhatsApp-шлюз агента обзвона (Evolution API на VPS wa-gateway-1, infra/whatsapp-gateway/)
    # URL вида https://wa.voksyai.online и AUTHENTICATION_API_KEY из /opt/voksy-wa/.env
    WHATSAPP_GATEWAY_URL: Optional[str] = os.getenv("WHATSAPP_GATEWAY_URL")
    WHATSAPP_GATEWAY_API_KEY: Optional[str] = os.getenv("WHATSAPP_GATEWAY_API_KEY")

    # =========================================================================
    # ✅ НОВОЕ v3.3: Cloudflare R2 Storage для записей звонков
    # =========================================================================
    
    R2_ACCESS_KEY: str = os.getenv("R2_ACCESS_KEY", "")
    R2_SECRET_KEY: str = os.getenv("R2_SECRET_KEY", "")
    R2_ENDPOINT: str = os.getenv("R2_ENDPOINT", "")
    R2_BUCKET: str = os.getenv("R2_BUCKET", "voicyfy")
    R2_PUBLIC_URL: str = os.getenv("R2_PUBLIC_URL", "")

    # =========================================================================
    # ✅ НОВОЕ: Composio — внешние коннекторы агента (Google Calendar, Gmail)
    # =========================================================================
    # Серверный API-ключ Composio (dashboard.composio.dev). Без него коннекторы
    # отключены — пользователь просто не увидит кнопок подключения.
    COMPOSIO_API_KEY: Optional[str] = os.getenv("COMPOSIO_API_KEY")

    # Auth Config ID на каждый toolkit (создаётся в дашборде Composio).
    # Нужен для link() — старта OAuth-флоу подключения аккаунта пользователя.
    COMPOSIO_AUTH_CONFIG_GOOGLECALENDAR: Optional[str] = os.getenv("COMPOSIO_AUTH_CONFIG_GOOGLECALENDAR")
    COMPOSIO_AUTH_CONFIG_GMAIL: Optional[str] = os.getenv("COMPOSIO_AUTH_CONFIG_GMAIL")
    # Instagram (Business/Creator, Instagram Login через Meta) — обмен DM.
    COMPOSIO_AUTH_CONFIG_INSTAGRAM: Optional[str] = os.getenv("COMPOSIO_AUTH_CONFIG_INSTAGRAM")

    # =========================================================================
    # ✅ НОВОЕ: Личный Telegram-аккаунт агента (MTProto через Telethon)
    # =========================================================================
    # Креды MTProto-приложения с https://my.telegram.org/apps. Без них коннектор
    # Telegram отключён — пользователь не увидит кнопку подключения.
    TELEGRAM_API_ID: Optional[str] = os.getenv("TELEGRAM_API_ID")
    TELEGRAM_API_HASH: Optional[str] = os.getenv("TELEGRAM_API_HASH")
    # Ключ Fernet для шифрования StringSession в БД (сессия = полный доступ к
    # аккаунту, в открытом виде не храним). Генерация:
    # python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    TELEGRAM_SESSION_KEY: Optional[str] = os.getenv("TELEGRAM_SESSION_KEY")

    # =========================================================================

    # ✅ ИСПРАВЛЕНО: Улучшенные validators с детальными проверками
    @validator("HOST_URL")
    def validate_host_url(cls, v):
        if not v:
            raise ValueError("HOST_URL must be set - payment callbacks require a public URL!")

        if not v.startswith(("http://", "https://")):
            raise ValueError("HOST_URL must start with http:// or https://")

        # ✅ СТРОГАЯ проверка на localhost (webhook Finik требует публичный https)
        localhost_indicators = ["localhost", "127.0.0.1", "0.0.0.0", ".local"]
        if any(indicator in v.lower() for indicator in localhost_indicators):
            raise ValueError(
                "HOST_URL cannot be localhost or local domain - Finik webhooks require public access! "
                "Use public domain like https://yourdomain.com"
            )

        return v
    
    @validator("DATABASE_URL")
    def validate_database_url(cls, v):
        if not v and not cls.__dict__.get('DEBUG', False):
            raise ValueError("DATABASE_URL must be set in production mode")
        return v
    
    @validator("EMAIL_PASSWORD")
    def validate_email_password(cls, v):
        """Проверяем, что EMAIL_PASSWORD задан"""
        if not v:
            print("⚠️ WARNING: EMAIL_PASSWORD is not set - email verification will not work!")
        return v
    
    @validator("FINIK_ACCOUNT_ID")
    def validate_finik_config(cls, v, values):
        """Мягкая проверка конфигурации Finik — не роняем приложение, только предупреждаем."""
        missing = []
        if not values.get("FINIK_API_KEY"):
            missing.append("FINIK_API_KEY")
        if not values.get("FINIK_PRIVATE_PEM"):
            missing.append("FINIK_PRIVATE_PEM")
        if not v:
            missing.append("FINIK_ACCOUNT_ID")
        if missing:
            print(f"⚠️ WARNING: Finik payments not fully configured, missing: {', '.join(missing)}")
        return v

    # ✅ НОВЫЙ validator для Voximplant Partner Integration
    @validator("VOXIMPLANT_PARENT_API_KEY")
    def validate_voximplant_config(cls, v, values):
        """Проверяем конфигурацию Voximplant Partner"""
        account_id = values.get('VOXIMPLANT_PARENT_ACCOUNT_ID')
        
        if account_id and not v:
            print("⚠️ WARNING: VOXIMPLANT_PARENT_ACCOUNT_ID is set but VOXIMPLANT_PARENT_API_KEY is missing!")
        
        if v and not account_id:
            print("⚠️ WARNING: VOXIMPLANT_PARENT_API_KEY is set but VOXIMPLANT_PARENT_ACCOUNT_ID is missing!")
        
        if account_id and v:
            print(f"✅ Voximplant Partner configured: Account ID {account_id}")
        
        return v
    
    # ✅ НОВОЕ v3.3: Validator для Cloudflare R2
    @validator("R2_PUBLIC_URL")
    def validate_r2_config(cls, v, values):
        """Проверяем конфигурацию R2"""
        access_key = values.get('R2_ACCESS_KEY')
        secret_key = values.get('R2_SECRET_KEY')
        endpoint = values.get('R2_ENDPOINT')
        bucket = values.get('R2_BUCKET')
        
        if access_key and secret_key and endpoint:
            if v:
                print(f"✅ Cloudflare R2 configured: {bucket}")
            else:
                print("⚠️ WARNING: R2 credentials set but R2_PUBLIC_URL is missing!")
        else:
            if any([access_key, secret_key, endpoint, v]):
                print("⚠️ WARNING: Partial R2 configuration - recordings will not be saved!")
            # Не выводим предупреждение если R2 полностью не настроен - это опционально
        
        return v
    
    class Config:
        """Pydantic settings configuration"""
        env_file = ".env"
        env_file_encoding = "utf-8"
        case_sensitive = True

# Create a global settings instance
try:
    settings = Settings()
    print("✅ Configuration loaded successfully")
    
    # Проверяем Email настройки
    if settings.EMAIL_PASSWORD:
        print(f"📧 Email configured: {settings.EMAIL_FROM} via {settings.EMAIL_HOST}:{settings.EMAIL_PORT}")
    else:
        print("⚠️ Email not configured - verification emails will not work")
    
    # ✅ Проверяем Voximplant Partner настройки
    if settings.VOXIMPLANT_PARENT_ACCOUNT_ID and settings.VOXIMPLANT_PARENT_API_KEY:
        print(f"📞 Voximplant Partner configured: Account {settings.VOXIMPLANT_PARENT_ACCOUNT_ID}")
        if settings.VOXIMPLANT_TEMPLATE_ACCOUNT_ID:
            print(f"   Template account: {settings.VOXIMPLANT_TEMPLATE_ACCOUNT_ID}")
        else:
            print("   ⚠️ No template account - will create empty child accounts")
    else:
        print("ℹ️  Voximplant Partner not configured - telephony features disabled")
    
    # ✅ НОВОЕ v3.3: Проверяем R2 настройки
    if settings.R2_ACCESS_KEY and settings.R2_SECRET_KEY and settings.R2_ENDPOINT:
        print(f"💾 R2 Storage configured: {settings.R2_BUCKET}")
        if settings.R2_PUBLIC_URL:
            print(f"   Public URL: {settings.R2_PUBLIC_URL}")
        else:
            print("   ⚠️ R2_PUBLIC_URL not set - recordings won't be publicly accessible")
    else:
        print("ℹ️  R2 Storage not configured - call recordings will use temporary Voximplant URLs")

    # ✅ Проверяем Composio (коннекторы агента)
    if settings.COMPOSIO_API_KEY:
        _cfgd = [
            name for name, val in (
                ("GoogleCalendar", settings.COMPOSIO_AUTH_CONFIG_GOOGLECALENDAR),
                ("Gmail", settings.COMPOSIO_AUTH_CONFIG_GMAIL),
                ("Instagram", settings.COMPOSIO_AUTH_CONFIG_INSTAGRAM),
            ) if val
        ]
        print(f"🔌 Composio configured. Auth configs: {', '.join(_cfgd) if _cfgd else 'none (set COMPOSIO_AUTH_CONFIG_*)'}")
    else:
        print("ℹ️  Composio not configured - agent connectors (Calendar/Gmail) disabled")

except Exception as e:
    print(f"❌ Configuration error: {str(e)}")
    print("Please check your .env file and fix the configuration issues.")
    raise
