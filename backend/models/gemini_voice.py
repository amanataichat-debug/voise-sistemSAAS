"""
Голоса библиотеки Gemini 4 Live, открытые владельцам платформы (ветка 0312-2026, 03.12.2026).

У Gemini 4 Live (`gemini-4-live`) больше 2000 готовых голосов (у 3.8 Live — 30). Google отдаёт их списком
`GET /v1beta/voices?type=prebuilt&language_code=…` (фильтры: язык, регион, акцент, пол, высота, поиск);
у готового голоса id — имя диктора, оно же уходит в setup как `prebuiltVoiceConfig.voiceName`.

Показывать владельцам все 2000 нельзя — выбираем: скрипт `scripts/gemini_voices.py` ищет голоса (например,
кыргызские и русские) и записывает выбранные сюда. Реестр в памяти — `backend/services/gemini_voices.py`,
кабинет показывает их рядом с 30 классическими голосами. Таблицу создаёт app.ensure_gemini_voice_table().
Классические 30 голосов здесь не хранятся (они в коде: GEMINI_LIVE_VOICES); строка с именем классического голоса
задаёт ему только характер (`style`) и подпись.
"""

from sqlalchemy import Boolean, Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func

from .base import Base


class GeminiLibraryVoice(Base):
    __tablename__ = "gemini_library_voices"

    id = Column(Integer, primary_key=True)
    voice_name = Column(String(120), unique=True, nullable=False, index=True)  # id голоса у Google (имя диктора)
    title = Column(String(120), nullable=True)            # подпись для владельца (если пусто — имя голоса)
    gender = Column(String(1), nullable=True)             # f | m — грамматический род в промпте
    language_code = Column(String(20), nullable=True)     # BCP-47 голоса из библиотеки (ky, ru-RU …)
    accent = Column(String(80), nullable=True)
    description = Column(Text, nullable=True)
    # характер голоса (стиль общения): ключ backend/services/voice_styles.STYLES — humor, irony, logic …
    # Строка может быть и у классического голоса (Aoede …): тогда она хранит только характер и подпись.
    style = Column(String(20), nullable=True)
    active = Column(Boolean, nullable=False, default=True, server_default="true")
    created_at = Column(DateTime(timezone=True), server_default=func.now())
