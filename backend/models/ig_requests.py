"""
Instagram: авто-принятие «Запросов на переписку» (ветка 0312-2026, 03.12.2026).

Почему это нужно. Входящие Instagram бот получает через Composio (core/instagram_poller.py), а
Composio видит только диалоги из «Основных» / «Общих». Человек, который пишет впервые и не
подписан на аккаунт, попадает в «Запросы» или «Скрытые запросы» (спам) — их Composio не отдаёт,
и бот молчит. Владелец переносил такие диалоги в «Общие» руками — после этого бот отвечал.

Что делает этот модуль. Неофициальный вход в Instagram владельца (библиотека instagrapi, как
приложение Instagram на телефоне): раз в минуту смотрим «Запросы» и «Скрытые запросы» и
принимаем личные (не групповые) диалоги. После принятия диалог в «Общих» — его видит Composio,
и дальше бот отвечает как обычно.

Одна строка на агента. Пароль НЕ хранится — только зашифрованная сессия (как у личного
Telegram). Таблицу создаёт app.ensure_ig_requests_tables() в начале старта.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID

from .base import Base


class IgRequestsStatus:
    LOGGING_IN = "logging_in"   # вход идёт (поток входа держит соединение)
    NEED_CODE = "need_code"     # Instagram просит код (2FA / «Это вы?») или подтверждение в приложении — ждём владельца
    ACTIVE = "active"           # вход есть, «Запросы» проверяются
    RELOGIN = "relogin"         # Instagram завершил сессию — нужен новый вход
    ERROR = "error"             # вход не удался (причина в last_error)
    OFF = "off"                 # владелец отключил


class AgentIgRequestsAccount(Base):
    __tablename__ = "agent_ig_requests_accounts"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    agent_config_id = Column(UUID(as_uuid=True), ForeignKey("agent_configs.id", ondelete="CASCADE"),
                             nullable=False, unique=True, index=True)

    username = Column(String(64), nullable=True)
    ig_user_id = Column(String(32), nullable=True)
    # Зашифрованные настройки клиента instagrapi (cookies, устройство) — без пароля
    session_enc = Column(Text, nullable=True)
    # Зашифрованное «устройство» (id телефона, cookies без входа): повторный вход идёт с того же
    # устройства — после «Это я» в приложении Instagram его уже знает (03.12.2026: каждое «Включить»
    # было новым телефоном, и подтверждение в приложении не помогало). Колонку добавляет
    # app.ensure_ig_requests_tables().
    device_enc = Column(Text, nullable=True)

    status = Column(String(20), nullable=False, default=IgRequestsStatus.OFF)
    # Код подтверждения: какой просит Instagram (2fa / email / sms / approve — «Это я» в приложении),
    # подсказка и сам код от владельца («approved» — владелец нажал «Я подтвердил»)
    code_kind = Column(String(16), nullable=True)
    code_hint = Column(String(200), nullable=True)
    # Число с экрана входа для подтверждения в приложении («выберите число 34»); несколько — через запятую
    code_number = Column(String(40), nullable=True)
    pending_code = Column(String(16), nullable=True)
    # Метка текущей попытки входа: новая попытка или отключение меняют её — старый поток выходит
    attempt = Column(String(32), nullable=True)
    login_started_at = Column(DateTime(timezone=True), nullable=True)

    accept_requests = Column(Boolean, nullable=False, default=True)   # «Запросы»
    accept_hidden = Column(Boolean, nullable=False, default=True)     # «Скрытые запросы» (спам)

    last_check_at = Column(DateTime(timezone=True), nullable=True)
    last_ok_at = Column(DateTime(timezone=True), nullable=True)
    next_check_at = Column(DateTime(timezone=True), nullable=True)
    fail_count = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)

    approved_total = Column(Integer, nullable=False, default=0)
    last_approved_at = Column(DateTime(timezone=True), nullable=True)
    last_approved = Column(JSONB, nullable=True)   # последние принятые: [{username, at, folder}]

    created_at = Column(DateTime(timezone=True), default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=datetime.utcnow, onupdate=datetime.utcnow,
                        nullable=False)
