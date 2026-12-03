"""
Task Scheduler для автоматического выполнения запланированных задач.
Проверяет каждые 30 секунд наличие задач, которые нужно выполнить.

✅ ВЕРСИЯ v4.0 - PARTNER INTEGRATION + LEGACY FALLBACK
✅ v4.0: Поддержка партнёрской интеграции Voximplant (VoximplantChildAccount)
✅ v4.0: Обратная совместимость со старой интеграцией (user.get_voximplant_config())
✅ v3.4: Восстановлена правильная логика user.get_voximplant_config()
✅ v3.3: Исправлено получение assistant_id (использует task.assistant_id)
✅ v3.2: Исправлена обработка response от Voximplant API
✅ v3.1: Добавлена передача custom_greeting (персонализированное приветствие)
✅ v3.0: Передача контекста задачи в Voximplant
"""

import asyncio
import json
import httpx
from datetime import datetime, timedelta, timezone
from sqlalchemy.orm import Session
from typing import Optional, Dict, Any, Tuple

from backend.core.logging import get_logger
from backend.core.spawn import spawn
from backend.models.task import Task, TaskStatus
from backend.models.contact import Contact
from backend.models.user import User
from backend.models.assistant import AssistantConfig
from backend.models.gemini_assistant import GeminiAssistantConfig
from backend.models.cartesia_assistant import CartesiaAssistantConfig
from backend.models.yandex_assistant import YandexAssistantConfig
from backend.models.grok_assistant import GrokAssistantConfig
from backend.models.fish_assistant import FishAssistantConfig
from backend.models.eleven_assistant import ElevenAssistantConfig
from backend.models.voximplant_child import VoximplantChildAccount
from backend.models.agent_config import AgentConfig
from backend.models.agent_contact import AgentContact
from backend.models.agent_call import AgentCall
from backend.services.voximplant_partner import get_voximplant_partner_service
from backend.services.agent_orchestrator import PreCallOrchestrator, PostCallOrchestrator

logger = get_logger(__name__)

# Voximplant API endpoint (для LEGACY интеграции)
VOXIMPLANT_API_URL = "https://api.voximplant.com/platform_api/StartScenarios/"

# Timezone по умолчанию
DEFAULT_TIMEZONE = "Asia/Bishkek"

# Анти-долбёж (карта, баг B1): минимальный интервал между дозвонами ОДНОМУ
# контакту. Если звонили меньше этого времени назад — повторный звонок не
# набираем сейчас, а переносим. Клиент сбросил/не ответил → агент не долбит
# подряд, перезвонит позже (во второй половине дня, в рабочем окне).
CALL_RETRY_COOLDOWN = timedelta(hours=3)
# После СОСТОЯВШЕГОСЯ разговора (клиент попросил перезвонить «через час») пауза
# короткая: 3 часа держали бы «через 2 часа» до вечера (0311-call-guard).
CALLBACK_AFTER_TALK_COOLDOWN = timedelta(minutes=15)

# Провайдеры со своим исходящим сценарием. Каскаду нужна цепочка
# vox-turn-taking + outbound_cascade, Fish — прокси синтеза (/ws/fish/tts/…);
# общий outbound_crm ни того, ни другого не умеет.
OUTBOUND_RULE_BY_TYPE = {
    "cascade": "outbound_cascade",
    "fish": "outbound_fish",
}
DEFAULT_OUTBOUND_RULE = "outbound_crm"


def _outbound_rule_name(assistant_type: Optional[str]) -> str:
    """Имя правила Voximplant для исходящего звонка этим типом ассистента."""
    return OUTBOUND_RULE_BY_TYPE.get(assistant_type, DEFAULT_OUTBOUND_RULE)



# Звонок агента без номера собственной телефонии (sip_phone_numbers с allow_outbound).
NO_OUTBOUND_NUMBER_MESSAGE = (
    "Нет номера для исходящих звонков. Подключите номер в настройках агента."
)

class TaskScheduler:
    """
    Планировщик задач для автоматических звонков.
    
    ✅ v4.0: Поддержка двух типов интеграции:
        1. НОВАЯ: VoximplantChildAccount (партнёрская интеграция)
        2. LEGACY: user.get_voximplant_config() (старая интеграция)
    
    ✅ v3.4: Правильная логика user.get_voximplant_config()
    ✅ v3.3: Правильное получение assistant_id из task
    ✅ v3.2: Корректная обработка response
    ✅ v3.1: Поддержка custom_greeting
    ✅ v3.0: Передача контекста задачи
    """
    
    def __init__(self, check_interval: int = 30):
        """
        Args:
            check_interval: Интервал проверки в секундах (по умолчанию 30 сек)
        """
        self.check_interval = check_interval
        self.is_running = False
        
    async def start(self):
        """Запуск планировщика"""
        if self.is_running:
            logger.warning("[TASK-SCHEDULER] Already running")
            return
            
        self.is_running = True
        logger.info(f"[TASK-SCHEDULER] Started (check every {self.check_interval}s)")
        logger.info(f"[TASK-SCHEDULER] ✅ v4.0: Partner + Legacy integration support")
        
        while self.is_running:
            try:
                await self.check_and_execute_tasks()
            except Exception as e:
                logger.error(f"[TASK-SCHEDULER] Error: {e}", exc_info=True)
            
            # Ждём перед следующей проверкой
            await asyncio.sleep(self.check_interval)
    
    def stop(self):
        """Остановка планировщика"""
        self.is_running = False
        logger.info("[TASK-SCHEDULER] Stopped")
    
    async def check_and_execute_tasks(self):
        """Проверка и выполнение задач (agent + regular)"""
        # Импорт здесь, а не наверху файла — см. комментарий в backend/core/scheduler.py
        # (02.11.2026): цикл backend.core ↔ backend.db.session рвался по-разному в
        # зависимости от того, какой модуль процесс импортировал первым.
        from backend.db.session import SessionLocal
        db = SessionLocal()

        try:
            now = datetime.utcnow()

            # 1. AGENT TASKS (is_agent_task=True)
            # channel="owner" (B3) — это задача-напоминание ВЛАДЕЛЬЦУ (handoff:
            # позвонить/подключить клиента), а не действие агента. Планировщик
            # её НЕ исполняет: она просто висит в «Ближайшие задачи», владелец
            # закрывает её сам. Поэтому исключаем из выборки на исполнение.
            agent_tasks = db.query(Task).filter(
                Task.status == TaskStatus.SCHEDULED,
                Task.scheduled_time <= now,
                Task.is_agent_task == True,
                Task.channel != "owner",
            ).all()

            # 2. REGULAR TASKS (is_agent_task=False or NULL)
            regular_tasks = db.query(Task).filter(
                Task.status == TaskStatus.SCHEDULED,
                Task.scheduled_time <= now,
                Task.is_agent_task != True
            ).all()

            total = len(agent_tasks) + len(regular_tasks)

            # Прогрев клиентов за 25–35 мин до запланированных звонков
            # (ветка 1810-anri-sales-logic). Делается на каждом тике, независимо
            # от того, есть ли сейчас задачи «на выполнение».
            try:
                from backend.services import call_warmup
                await call_warmup.scan_and_send(db)
            except Exception as e:
                logger.warning(f"[TASK-SCHEDULER] call warmup scan failed: {e}")

            # Напоминания владельцу (channel="owner"): в назначенное время — в его Telegram-бот, один раз.
            try:
                from backend.services import owner_notifications
                await owner_notifications.send_due_reminders(db, now)
            except Exception as e:
                logger.warning(f"[TASK-SCHEDULER] owner reminders failed: {e}")
                db.rollback()

            if not total:
                logger.debug(f"[TASK-SCHEDULER] No pending tasks at {now}")
                return

            logger.info(f"[TASK-SCHEDULER] Found {total} tasks ({len(agent_tasks)} agent, {len(regular_tasks)} regular)")

            for task in agent_tasks:
                await self.execute_agent_task(task, db)

            for task in regular_tasks:
                await self.execute_task(task, db)

        except Exception as e:
            logger.error(f"[TASK-SCHEDULER] Error checking tasks: {e}", exc_info=True)
        finally:
            db.close()
    
    def _get_assistant_info(self, task: Task, db: Session) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """
        Получить информацию об ассистенте из задачи.
        
        Returns:
            Tuple[assistant_id, assistant_name, assistant_type]
        """
        assistant_id = None
        assistant_name = "Unknown"
        assistant_type = None
        
        if task.assistant_id:
            # OpenAI Assistant
            assistant = db.query(AssistantConfig).filter(
                AssistantConfig.id == task.assistant_id
            ).first()
            if assistant:
                assistant_id = str(task.assistant_id)
                assistant_name = assistant.name
                assistant_type = "openai"
                logger.info(f"   Assistant: {assistant.name} (OpenAI)")
        elif task.gemini_assistant_id:
            # Gemini Assistant
            gemini_assistant = db.query(GeminiAssistantConfig).filter(
                GeminiAssistantConfig.id == task.gemini_assistant_id
            ).first()
            if gemini_assistant:
                assistant_id = str(task.gemini_assistant_id)
                assistant_name = gemini_assistant.name
                assistant_type = "gemini"
                logger.info(f"   Assistant: {gemini_assistant.name} (Gemini)")
        elif task.cartesia_assistant_id:
            # Cartesia Assistant
            cartesia_assistant = db.query(CartesiaAssistantConfig).filter(
                CartesiaAssistantConfig.id == task.cartesia_assistant_id
            ).first()
            if cartesia_assistant:
                assistant_id = str(task.cartesia_assistant_id)
                assistant_name = cartesia_assistant.name
                assistant_type = "cartesia"
                logger.info(f"   Assistant: {cartesia_assistant.name} (Cartesia)")
        elif task.yandex_assistant_id:
            # Yandex Assistant
            yandex_assistant = db.query(YandexAssistantConfig).filter(
                YandexAssistantConfig.id == task.yandex_assistant_id
            ).first()
            if yandex_assistant:
                assistant_id = str(task.yandex_assistant_id)
                assistant_name = yandex_assistant.name
                assistant_type = "yandex"
                logger.info(f"   Assistant: {yandex_assistant.name} (Yandex)")
        elif task.cascade_assistant_id:
            # Cascade Assistant (grok_assistant_configs, assistant_type='cascade')
            cascade_assistant = db.query(GrokAssistantConfig).filter(
                GrokAssistantConfig.id == task.cascade_assistant_id
            ).first()
            if cascade_assistant:
                assistant_id = str(task.cascade_assistant_id)
                assistant_name = cascade_assistant.name
                assistant_type = "cascade"
                logger.info(f"   Assistant: {cascade_assistant.name} (Cascade)")
        elif task.fish_assistant_id:
            # Fish Assistant (OpenAI Realtime в сценарии + озвучка Fish Audio)
            fish_assistant = db.query(FishAssistantConfig).filter(
                FishAssistantConfig.id == task.fish_assistant_id
            ).first()
            if fish_assistant:
                assistant_id = str(task.fish_assistant_id)
                assistant_name = fish_assistant.name
                assistant_type = "fish"
                logger.info(f"   Assistant: {fish_assistant.name} (Fish)")
        elif task.eleven_assistant_id:
            # Eleven Assistant (OpenAI Realtime текстом + ElevenLabs TTS), только через SIP-шлюз
            eleven_assistant = db.query(ElevenAssistantConfig).filter(
                ElevenAssistantConfig.id == task.eleven_assistant_id
            ).first()
            if eleven_assistant:
                assistant_id = str(task.eleven_assistant_id)
                assistant_name = eleven_assistant.name
                assistant_type = "eleven"
                logger.info(f"   Assistant: {eleven_assistant.name} (Eleven)")

        return assistant_id, assistant_name, assistant_type

    def _dial_gate(self, agent_contact, now_utc: datetime, agent_config=None, db=None) -> Optional[datetime]:
        """
        Детерминированный предохранитель перед исходящим дозвоном (карта, баги B1+B2).
        НЕ зависит от решений оркестратора — работает всегда, на уровне кода:
          * B2 — окно звонков агента (настройка «Звонки», по умолчанию 09–20 Бишкек;
            выключено — без ограничения по времени) — при исполнении задачи, не только при создании;
          * B1 — анти-долбёж: если контакту уже звонили менее CALL_RETRY_COOLDOWN
            назад, повтор не набираем сейчас.

        Возвращает None, если звонить можно прямо сейчас. Иначе — наивный UTC
        datetime, на который нужно перенести задачу (оставив её SCHEDULED).
        """
        from backend.core.timezone_utils import BISHKEK
        from backend.services.agent_tools import call_window

        now_local = now_utc.replace(tzinfo=timezone.utc).astimezone(BISHKEK)
        earliest = now_local

        # B1 — анти-долбёж: не раньше, чем через CALL_RETRY_COOLDOWN после прошлого звонка.
        last = getattr(agent_contact, "last_called_at", None)
        cooldown = CALL_RETRY_COOLDOWN
        if last is not None:
            if last.tzinfo is None:
                last = last.replace(tzinfo=timezone.utc)
            if db is not None and last + CALL_RETRY_COOLDOWN > now_utc.replace(tzinfo=timezone.utc):
                # Сверка с фактом (0311-call-guard): last_called_at мог поставить
                # разбор сообщения из мессенджера — тогда это не звонок; а если
                # последний звонок — состоявшийся разговор, перезвон по просьбе
                # клиента ждёт только короткую паузу.
                from backend.services.agent_contact_phones import voice_calls_since
                rows = voice_calls_since(db, agent_contact, agent_contact.user_id, last - timedelta(hours=2))
                if rows is not None and not rows:
                    last = None
                elif rows and rows[-1].answered_at is not None:
                    cooldown = CALLBACK_AFTER_TALK_COOLDOWN
        if last is not None:
            cooldown_until = last.astimezone(BISHKEK) + cooldown
            if cooldown_until > earliest:
                earliest = cooldown_until

        # B2 — поджать к окну звонков агента (None — окно выключено владельцем).
        window = call_window(agent_config)
        if window is not None:
            w_start, w_end = window
            if earliest.hour < w_start:
                earliest = earliest.replace(hour=w_start, minute=0, second=0, microsecond=0)
            elif earliest.hour >= w_end:
                earliest = (earliest + timedelta(days=1)).replace(
                    hour=w_start, minute=0, second=0, microsecond=0
                )

        if earliest <= now_local:
            return None
        return earliest.astimezone(timezone.utc).replace(tzinfo=None)

    def _missed_today_gate(self, agent_contact, task, agent_config, db) -> Optional[datetime]:
        """
        Подстраховка при исполнении (ветка 2110-client-memory): сегодня этому
        клиенту уже не дозвонились (строки sip_calls, в том числе ручной звонок со
        страницы «Телефония») и он с тех пор на связь не выходил — второй звонок в
        тот же день не набираем, переносим на завтра к началу окна звонков.
        Задачи на сегодня тулзы агента уже не ставят; это ловит те, что попали на
        сегодня иначе (перенос времени, задача, поставленная до недозвона).
        """
        from backend.core.timezone_utils import BISHKEK
        from backend.services.agent_contact_phones import missed_call_today
        from backend.services.agent_tools import call_window, CALL_WINDOW_START_HOUR

        today = datetime.now(timezone.utc).astimezone(BISHKEK).date()
        missed = missed_call_today(db, agent_contact, task.user_id, today)
        if missed is None:
            return None
        # Клиент после недозвона сам написал / позвонил, или звонок разминулся с его
        # сообщением «позвоните после 18» — та же проверка, что при постановке задачи
        # (agent_tools.missed_call_excused). Раньше планировщик переносил на завтра и такие.
        from backend.services.agent_tools import missed_call_excused
        if missed_call_excused(db, agent_contact, missed.created_at, datetime.now(timezone.utc)):
            return None
        window = call_window(agent_config)
        start_hour = window[0] if window is not None else CALL_WINDOW_START_HOUR
        tomorrow = datetime.combine(today + timedelta(days=1), datetime.min.time(), tzinfo=BISHKEK)
        logger.info(
            f"[TASK-SCHEDULER] Агентский звонок {task.id}: сегодня клиенту {agent_contact.id} уже "
            f"не дозвонились (звонок {missed.id}) — второй в тот же день не набираем"
        )
        return tomorrow.replace(hour=start_hour).astimezone(timezone.utc).replace(tzinfo=None)

    @staticmethod
    def _claim_task(db: Session, task: Task) -> bool:
        """
        Атомарно занять задачу: SCHEDULED → PENDING одним UPDATE (ветка 1111-clean-system).

        Планировщик запущен в каждом из 4 воркеров gunicorn. Раньше задача
        помечалась «в работе» обычным присваиванием после чтения — два воркера,
        прочитавшие её в один тик, набирали клиента дважды. Теперь выполняет
        только тот воркер, чей UPDATE изменил строку.
        """
        claimed = db.query(Task).filter(
            Task.id == task.id,
            Task.status == TaskStatus.SCHEDULED,
        ).update({"status": TaskStatus.PENDING}, synchronize_session=False)
        db.commit()
        if not claimed:
            return False
        db.refresh(task)
        return True

    @staticmethod
    def _release_task(db: Session, task: Task, when: Optional[datetime] = None) -> None:
        """Вернуть занятую задачу в очередь (перенос по окну звонков, агент выключен)."""
        task.status = TaskStatus.SCHEDULED
        if when is not None:
            task.scheduled_time = when
        db.commit()

    async def execute_agent_task(self, task: Task, db: Session):
        """
        Execute an agent task: create AgentCall, run PreCall with AgentContact,
        then initiate the call and launch PostCall.
        """
        try:
            if not self._claim_task(db, task):
                logger.info(f"[TASK-SCHEDULER] Agent task {task.id} already taken by another worker")
                return
            logger.info(f"[TASK-SCHEDULER] 🤖 Executing AGENT task {task.id}: {task.title}")

            # Get AgentContact first — оно определяет, какому агенту принадлежит звонок.
            agent_contact = None
            if task.agent_contact_id:
                agent_contact = db.query(AgentContact).filter(
                    AgentContact.id == task.agent_contact_id
                ).first()

            if not agent_contact:
                logger.error(f"[TASK-SCHEDULER] AgentContact not found for agent task {task.id}")
                task.status = TaskStatus.FAILED
                task.call_result = "AgentContact not found"
                db.commit()
                return

            # ✅ v3.1: резолвим КОНКРЕТНОГО агента по контакту (multi-agent).
            #   Fallback на первого агента юзера — для legacy-контактов без
            #   agent_config_id.
            agent_config = None
            if agent_contact.agent_config_id:
                agent_config = db.query(AgentConfig).filter(
                    AgentConfig.id == agent_contact.agent_config_id,
                    AgentConfig.user_id == task.user_id,
                ).first()
            if not agent_config:
                agent_config = db.query(AgentConfig).filter(
                    AgentConfig.user_id == task.user_id,
                ).order_by(AgentConfig.created_at.asc()).first()

            # Skip if the agent is missing or inactive (toggle off).
            # Leave the task SCHEDULED so it runs once the agent is re-activated.
            if not agent_config or not agent_config.is_active:
                logger.info(f"[TASK-SCHEDULER] Skipping agent task {task.id}: agent missing or inactive")
                self._release_task(db, task)
                return  # не помечаем как failed — просто пропускаем, ждём активации

            # B1+B2 (карта): детерминированный предохранитель перед дозвоном —
            # окно 09–20 Бишкек + анти-долбёж. Только для звонков; telegram-задачи
            # идут своим путём (сообщение, а не звонок). Задача остаётся SCHEDULED
            # и переносится на разрешённое время.
            # Звонок по прямой команде владельца (кнопка «Позвонить» в инбоксе, ветка
            # 0411-inbox) — владелец сам решил звонить сейчас: окно звонков агента и
            # анти-долбёж его не переносят (они ограничивают инициативу агента).
            owner_command = getattr(task, "created_by", None) == "owner"
            # Клиент в закрытом этапе (успех, отказ, не звонить) — звонок, поставленный
            # агентом раньше, не набираем (services/call_stop.py, 30.11.2026). Команда
            # владельца (инбокс, чат, голосовой помощник) — звоним.
            if (task.channel or "call") != "telegram" and getattr(task, "created_by", None) not in ("owner", "owner_chat"):
                from backend.services.call_stop import stage_label_if_closed
                closed_label = stage_label_if_closed(agent_contact, agent_config)
                if closed_label:
                    task.status = TaskStatus.CANCELLED
                    task.call_result = json.dumps({"error": "closed_stage", "stage": closed_label},
                                                  ensure_ascii=False)
                    db.commit()
                    logger.info(f"[TASK-SCHEDULER] 🛑 Agent task {task.id} cancelled: contact "
                                f"{agent_contact.id} in closed stage «{closed_label}»")
                    return
            # «Агент звонит только один раз — клиент замолчал» и «клиент просил не звонить / не писать»
            # (services/call_policy.py, 03.12.2026): задачу, поставленную агентом раньше, не исполняем.
            from backend.services import call_policy
            policy_block = call_policy.task_block_reason(task, agent_config, agent_contact)
            if policy_block:
                task.status = TaskStatus.CANCELLED
                task.call_result = json.dumps({"error": policy_block}, ensure_ascii=False)
                db.commit()
                logger.info(f"[TASK-SCHEDULER] 🛑 Agent task {task.id} cancelled: {policy_block} "
                            f"(contact {agent_contact.id})")
                return
            # Переход на второй канал после недозвона по первому (WhatsApp → О! или наоборот) —
            # продолжение той же попытки: окно и анти-долбёж его не переносят (call_retry ставит его сам).
            channel_switch = getattr(task, "call_route", None) in ("o_fallback", "wa_fallback")
            if (task.channel or "call") != "telegram" and not owner_command and not channel_switch:
                postpone_to = self._dial_gate(agent_contact, datetime.utcnow(), agent_config, db)
                if postpone_to is None:
                    postpone_to = self._missed_today_gate(agent_contact, task, agent_config, db)
                if postpone_to is not None:
                    self._release_task(db, task, postpone_to)
                    logger.info(
                        f"[TASK-SCHEDULER] ⏳ Agent task {task.id} перенесена на {postpone_to} UTC "
                        f"(окно звонков агента / анти-долбёж, контакт {agent_contact.id})"
                    )
                    return

            # Lock task immediately
            task.status = TaskStatus.PENDING
            task.call_started_at = datetime.utcnow()
            db.commit()

            # Get user
            user = db.query(User).filter(User.id == task.user_id).first()
            if not user:
                logger.error(f"[TASK-SCHEDULER] User not found for agent task {task.id}")
                task.status = TaskStatus.FAILED
                task.call_result = "User not found"
                db.commit()
                return

            # ✅ Блокировка звонков при отсутствии доступа к агенту (триал истёк и
            #   тариф не profi). Дублирует scheduler-блокер.
            # Старт (reactive) ставит отложенные сообщения в Telegram: для них достаточно доступа
            # к чату агента, звонки — при полном доступе, а звонок по команде владельца
            # (кнопка «Позвонить» в инбоксе) — тоже при доступе к боту.
            has_access = (
                user.has_agent_chat_access() if (task.channel or "call") == "telegram"
                else (user.has_active_agent_subscription()
                      or (owner_command and user.has_agent_chat_access()))
            )
            if not has_access:
                task.status = TaskStatus.CANCELLED
                task.call_result = json.dumps({"error": "subscription_expired"})
                db.commit()
                logger.warning(f"[TASK-SCHEDULER] Skipping agent task {task.id} — no agent access")
                return

            # 🆕 Telegram-задача: вместо звонка — отложенное сообщение с личного
            # Telegram-аккаунта (текст составит оркестратор в момент отправки).
            if (task.channel or "call") == "telegram":
                await self.execute_agent_telegram_task(task, agent_contact, agent_config, user, db)
                return

            # Get assistant info
            assistant_id, assistant_name, assistant_type = self._get_assistant_info(task, db)
            if not assistant_id or not assistant_type:
                logger.error(f"[TASK-SCHEDULER] No valid assistant for agent task {task.id}")
                task.status = TaskStatus.FAILED
                task.call_result = "Assistant not found"
                db.commit()
                return

            # Create AgentCall record
            agent_call = AgentCall(
                agent_contact_id=agent_contact.id,
                agent_config_id=agent_config.id if agent_config else None,
                user_id=user.id,
                source_task_id=task.id,
                status="calling",
                scheduled_at=task.scheduled_time,
                started_at=datetime.utcnow(),
            )
            db.add(agent_call)
            db.flush()

            # Link task to agent_call
            task.agent_call_id = agent_call.id

            # Контакт остаётся в своей стадии воронки во время звонка. Факт
            # «идёт звонок» фиксируется в AgentCall.status / Task.status, а
            # стадию контакта меняет только PostCall по итогу — и только если
            # для этого есть основание (см. stage_from_decision).
            db.commit()

            # PreCall with AgentContact.
            # v3 agents use OpenRouter (system key) → run regardless of user's OpenAI key.
            # v2 (legacy) agents require the user's OpenAI key.
            can_orchestrate = agent_config and (
                agent_config.uses_hardcoded_prompt or user.openai_api_key
            )
            if can_orchestrate:
                try:
                    pre_call = PreCallOrchestrator()
                    pre_result = await pre_call.run(task, agent_contact, agent_call, agent_config, user, db)
                    logger.info(f"[TASK-SCHEDULER] ✅ Agent PreCall completed: {pre_result.get('call_strategy', '')[:80]}")
                except Exception as e:
                    logger.error(f"[TASK-SCHEDULER] ⚠️ Agent PreCall failed (continuing): {e}")

            # Determine which integration to use for the call
            # Use agent_contact.phone as the number to call
            phone_number = agent_contact.phone
            contact_name = agent_contact.name or ""

            child_account: Optional[VoximplantChildAccount] = None
            if hasattr(user, 'voximplant_child_account') and user.voximplant_child_account:
                child_account = user.voximplant_child_account

            call_session_id = None
            call_success = False

            sip_number = self._sip_number_for(
                user, task, assistant_type, db,
                preferred=getattr(task, "caller_id", None) or (agent_config.default_caller_id if agent_config else None),
            )
            # Канал звонка решает код (ТЗ docs/tz_whatsapp_calls.md, 5.3): номер O! → SIP-шлюз оператора,
            # иначе — WhatsApp, если у агента подключён номер звонков WhatsApp с исходящими.
            wa_account = self._whatsapp_route_for(agent_contact, db, getattr(task, "call_route", None))
            if wa_account is not None:
                call_session_id, call_success = await self._agent_call_via_whatsapp(
                    task, agent_contact, wa_account, assistant_id, assistant_name, assistant_type, db
                )
            elif sip_number is not None:
                call_session_id, call_success = await self._agent_call_via_sip_gateway(
                    task, agent_contact, sip_number, assistant_id, assistant_name, assistant_type, db
                )
            elif assistant_type == "eleven":
                # Eleven звонит только через собственный SIP-шлюз (Voximplant выключен).
                logger.warning(f"[TASK-SCHEDULER] ❌ No SIP number with outbound for agent task {task.id}")
                task.status = TaskStatus.FAILED
                task.call_result = NO_OUTBOUND_NUMBER_MESSAGE
                agent_call.status = "failed"
                agent_call.call_result = NO_OUTBOUND_NUMBER_MESSAGE
                db.commit()
                return
            elif child_account and child_account.can_make_outbound_calls:
                call_session_id, call_success = await self._agent_call_via_partner(
                    task, agent_contact, child_account, assistant_id, assistant_name, assistant_type, db
                )
            elif user.has_voximplant_config():
                call_session_id, call_success = await self._agent_call_via_legacy(
                    task, agent_contact, user, assistant_id, assistant_name, assistant_type, db
                )
            else:
                logger.error(f"[TASK-SCHEDULER] ❌ No outbound number for agent task {task.id}")
                task.status = TaskStatus.FAILED
                task.call_result = NO_OUTBOUND_NUMBER_MESSAGE
                agent_call.status = "failed"
                agent_call.call_result = NO_OUTBOUND_NUMBER_MESSAGE
                db.commit()
                return

            if call_success and call_session_id and (sip_number is not None or wa_account is not None):
                # SIP-шлюз: звонок только в очереди. Итог (COMPLETED/FAILED) проставит событие моста,
                # PostCall запустит AgentCallFinalizer по концу звонка — опрашивать базу не нужно.
                agent_call.call_session_id = str(call_session_id)
                task.call_session_id = str(call_session_id)
                task.status = TaskStatus.PENDING  # 'в работе' (CALLING в проде в enum может не быть)
                task.call_result = f"Agent call queued on SIP gateway. Session: {call_session_id}"
                db.commit()
            elif call_success and call_session_id:
                agent_call.call_session_id = str(call_session_id)
                task.call_session_id = str(call_session_id)
                task.status = TaskStatus.COMPLETED
                task.call_completed_at = datetime.utcnow()
                task.call_result = f"Agent call initiated. Session: {call_session_id}"
                db.commit()

                # Launch PostCall with agent_call_id (v3 → OpenRouter, v2 → user OpenAI key)
                if can_orchestrate:
                    spawn(
                        PostCallOrchestrator.poll_and_run(
                            agent_call_id=str(agent_call.id),
                            agent_config_id=str(agent_config.id),
                            user_openai_key=user.openai_api_key or "",
                        )
                    )
                    logger.info(f"[TASK-SCHEDULER] 🤖 Agent PostCall started for call {agent_call.id}")
            else:
                task.status = TaskStatus.FAILED
                task.call_result = task.call_result or "Call failed"
                agent_call.status = "failed"
                db.commit()

        except Exception as e:
            logger.error(f"[TASK-SCHEDULER] Error in agent task {task.id}: {e}", exc_info=True)
            try:
                task.status = TaskStatus.FAILED
                task.call_result = f"Internal error: {str(e)}"
                db.commit()
            except Exception:
                pass

    async def execute_agent_telegram_task(self, task: Task, agent_contact, agent_config, user, db: Session):
        """
        Исполнить агентскую задачу с channel="telegram": один прогон оркестратора,
        который по памяти контакта, хронологии и инструкции из task.description
        составляет сообщение и отправляет его с личного Telegram-аккаунта агента
        (PostCallOrchestrator.run_for_scheduled_telegram). Звонилка не участвует.

        Вызывается из execute_agent_task ПОСЛЕ общих проверок (контакт найден,
        агент активен, подписка активна); задача уже залочена (PENDING).
        """
        from backend.services import telegram_user_service
        from backend.services.agent_tools import fn_send_telegram_notification

        agent_call = None
        try:
            # Личный TG-аккаунт мог отвалиться между постановкой и исполнением.
            # Не роняем задачу молча: FAILED + уведомление владельцу через бота.
            account_ok = (
                telegram_user_service.is_configured()
                and telegram_user_service.account_connected(db, agent_config.id)
            )
            # Прогон реализован только для v3-агентов (OpenRouter): тул
            # schedule_telegram_message домешивается только им.
            if not getattr(agent_config, "uses_hardcoded_prompt", False):
                account_ok = False

            if not account_ok:
                task.status = TaskStatus.FAILED
                task.call_result = json.dumps(
                    {"error": "telegram_account_unavailable"}, ensure_ascii=False
                )
                task.call_completed_at = datetime.utcnow()
                db.commit()
                logger.warning(
                    f"[TASK-SCHEDULER] ✉️ Telegram task {task.id} failed: personal TG account unavailable"
                )
                try:
                    await fn_send_telegram_notification(
                        {
                            "message": (
                                f"⚠️ Не смог отправить запланированное сообщение в Telegram "
                                f"контакту {agent_contact.name or agent_contact.phone}: "
                                f"личный Telegram-аккаунт не подключён. "
                                f"Задача: «{task.title}». Подключите аккаунт и создайте задачу заново."
                            )
                        },
                        agent_config, db,
                    )
                except Exception as ne:
                    logger.warning(f"[TASK-SCHEDULER] Owner notify failed: {ne}")
                return

            # Запись в истории агента (лента/модалка на agent.html); канал события
            # определится по postcall_log.call_direction="telegram_outbound".
            agent_call = AgentCall(
                agent_contact_id=agent_contact.id,
                agent_config_id=agent_config.id,
                user_id=user.id,
                source_task_id=task.id,
                status="calling",
                direction="outbound",
                scheduled_at=task.scheduled_time,
                started_at=datetime.utcnow(),
                postcall_log={"call_direction": "telegram_outbound"},  # не звонок (0311-call-guard)
            )
            db.add(agent_call)
            db.flush()
            task.agent_call_id = agent_call.id
            db.commit()

            # Владелец ведёт переписку с клиентом сам (или остановил агента):
            # сообщение не отправляем, в истории агента — пометка почему.
            from backend.services import agent_pause
            if agent_pause.is_paused(agent_contact):
                note = (f"Не отправлено: {agent_pause.describe(agent_contact)} "
                        f"(владелец ведёт переписку с клиентом сам).")
                agent_call.status = "answered"
                agent_call.post_call_decision = "SUCCESS"
                agent_call.transcript = (task.description or task.title or "").strip()
                agent_call.call_result = note
                agent_call.completed_at = datetime.utcnow()
                agent_call.postcall_log = {
                    "call_direction": "telegram_outbound",
                    "message_sent": False,
                    "skipped_reason": "ai_paused",
                    "note": note,
                    "tool_calls": [],
                    "final_decision": "SUCCESS",
                    "analyzed_at": datetime.utcnow().isoformat(),
                }
                task.status = TaskStatus.COMPLETED
                task.call_result = json.dumps({"skipped": "ai_paused", "note": note}, ensure_ascii=False)
                task.call_completed_at = datetime.utcnow()
                db.commit()
                logger.info(f"[TASK-SCHEDULER] ✉️ Telegram task {task.id} skipped: contact {agent_contact.id} paused")
                return

            orchestrator = PostCallOrchestrator()
            await orchestrator.run_for_scheduled_telegram(
                agent_call, agent_contact, agent_config, user, task, db
            )
            # Статусы task/agent_call проставил прогон (_analyze_v3_openrouter);
            # фиксируем время завершения задачи.
            task.call_completed_at = datetime.utcnow()
            db.commit()
            logger.info(f"[TASK-SCHEDULER] ✉️ Telegram task {task.id} completed")

        except Exception as e:
            logger.error(f"[TASK-SCHEDULER] Error in telegram task {task.id}: {e}", exc_info=True)
            try:
                task.status = TaskStatus.FAILED
                task.call_result = f"Internal error: {str(e)}"
                # Не оставляем событие вечно в 'calling' — иначе оно навсегда
                # скроется из истории (список показывает только финализированные).
                if agent_call is not None and agent_call.status == "calling":
                    agent_call.status = "failed"
                    agent_call.completed_at = datetime.utcnow()
                db.commit()
            except Exception:
                pass

    # =========================================================================
    # ✅ Собственный SIP-шлюз (infra/sip-gateway): исходящие без Voximplant
    # =========================================================================

    def _sip_number_for(self, user, task, assistant_type: str, db, preferred: Optional[str] = None):
        """
        Номер оператора для исходящего через SIP-шлюз, либо None (тогда Voximplant).
        Условия: у пользователя есть активный номер с разрешёнными исходящими и
        тип ассистента поддерживается телефонным хендлером (openai, gemini, fish, eleven).
        """
        try:
            from backend.models.sip_gateway import SIP_SUPPORTED_ASSISTANT_TYPES
            from backend.services.sip_gateway_service import SipGatewayService
            if assistant_type not in SIP_SUPPORTED_ASSISTANT_TYPES:
                return None
            return SipGatewayService.outbound_number_for_user(db, user.id, preferred or getattr(task, "caller_id", None))
        except Exception as e:
            logger.warning(f"[TASK-SCHEDULER] SIP gateway lookup failed: {e}")
            return None

    def _sip_call_metadata(self, task, contact_name: str) -> dict:
        return {
            k: v for k, v in {
                "contact_name": contact_name or "",
                "task_title": task.title or "",
                "task_description": task.description or "",
                "custom_greeting": task.custom_greeting or "",
                "source": "task_scheduler",
            }.items() if v
        }

    def _whatsapp_route_for(self, agent_contact, db, route=None):
        """Аккаунт звонков WhatsApp для этого звонка или None (порядок каналов задачи — tasks.call_route)."""
        try:
            from backend.services import wa_call_service
            channel, account, _ = wa_call_service.choose_outbound_channel(db, agent_contact.agent_config_id,
                                                                          agent_contact, route=route)
            return account if channel == "whatsapp" else None
        except Exception as e:
            logger.warning(f"[TASK-SCHEDULER] WhatsApp call route check failed: {e}")
            try:
                db.rollback()
            except Exception:
                pass
            return None

    async def _agent_call_via_whatsapp(
        self, task, agent_contact, account, assistant_id, assistant_name, assistant_type, db
    ) -> Tuple[Optional[str], bool]:
        """Исходящий агента через шлюз звонков WhatsApp. Итог звонка проставит событие шлюза, PostCall — финализатор."""
        from backend.services import wa_call_service
        try:
            metadata = self._sip_call_metadata(task, agent_contact.name or "")
            agent_call = db.get(AgentCall, task.agent_call_id) if task.agent_call_id else None
            if agent_call is not None and agent_call.call_strategy:
                metadata["call_strategy"] = agent_call.call_strategy[:1500]
            to_number = wa_call_service.whatsapp_dial_number(agent_contact)
            call = wa_call_service.queue_outbound_call(
                db, account=account, to_number=to_number, assistant_type=assistant_type, assistant_id=assistant_id,
                metadata=metadata, task_id=task.id,
            )
            logger.info(f"[TASK-SCHEDULER] 📞 WhatsApp call queued: +{account.phone} -> {to_number} "
                        f"({assistant_name}), call {call.id}")
            return str(call.id), True
        except ValueError as e:
            # Лимит против блокировки, кошелёк, клиент ещё не писал — причина для владельца, не сбой
            logger.warning(f"[TASK-SCHEDULER] WhatsApp call rejected for task {task.id}: {e}")
            task.call_result = str(e)
            return None, False
        except Exception as e:
            logger.error(f"[TASK-SCHEDULER] ❌ WhatsApp call queue failed: {e}", exc_info=True)
            task.call_result = f"WhatsApp call error: {e}"
            return None, False

    async def _agent_call_via_sip_gateway(
        self, task, agent_contact, sip_number, assistant_id, assistant_name, assistant_type, db
    ) -> Tuple[Optional[str], bool]:
        """Поставить исходящий агентский звонок в очередь SIP-шлюза. Итог звонка проставит событие моста."""
        from backend.services.sip_gateway_service import SipGatewayService
        try:
            metadata = self._sip_call_metadata(task, agent_contact.name or "")
            # Стратегия PreCall доходит до голосового агента (в контекст звонка), не только до PostCall
            agent_call = db.get(AgentCall, task.agent_call_id) if task.agent_call_id else None
            if agent_call is not None and agent_call.call_strategy:
                metadata["call_strategy"] = agent_call.call_strategy[:1500]
            # Номер для звонка: второй номер на O!, если клиент дал его в переписке (ветка 2110-client-memory).
            from backend.services.agent_contact_phones import dial_number
            to_number = dial_number(agent_contact)
            call = SipGatewayService.queue_outbound_call(
                db,
                user_id=task.user_id,
                to_number=to_number,
                caller_number=sip_number,
                assistant_type=assistant_type,
                assistant_id=assistant_id,
                metadata=metadata,
                task_id=task.id,
            )
            logger.info(f"[TASK-SCHEDULER] 📞 SIP call queued: {sip_number.phone_number} -> {to_number} ({assistant_name}), call {call.id}")
            return str(call.id), True
        except ValueError as e:
            # Номер не проходит через транк (не O!) — причина для пользователя, не сбой
            logger.warning(f"[TASK-SCHEDULER] SIP call rejected for task {task.id}: {e}")
            task.call_result = str(e)
            return None, False
        except Exception as e:
            logger.error(f"[TASK-SCHEDULER] ❌ SIP gateway queue failed: {e}", exc_info=True)
            task.call_result = f"SIP gateway error: {e}"
            return None, False

    async def _execute_via_sip_gateway(self, task, contact, sip_number, assistant_id, assistant_type, db) -> None:
        """Обычная (не агентская) задача через SIP-шлюз. Статус задачи доводит событие моста."""
        from backend.services.sip_gateway_service import SipGatewayService
        try:
            call = SipGatewayService.queue_outbound_call(
                db,
                user_id=task.user_id,
                to_number=contact.phone,
                caller_number=sip_number,
                assistant_type=assistant_type,
                assistant_id=assistant_id,
                metadata=self._sip_call_metadata(task, getattr(contact, "name", "") or ""),
                task_id=task.id,
            )
            task.call_session_id = str(call.id)
            task.status = TaskStatus.COMPLETED
            task.call_completed_at = datetime.utcnow()
            task.call_result = f"Call queued on SIP gateway. Session: {call.id}"
            db.commit()
        except Exception as e:
            logger.error(f"[TASK-SCHEDULER] ❌ SIP gateway queue failed: {e}", exc_info=True)
            task.status = TaskStatus.FAILED
            task.call_result = f"SIP gateway error: {e}"
            db.commit()

    async def _agent_call_via_partner(
        self, task, agent_contact, child_account, assistant_id, assistant_name, assistant_type, db
    ) -> Tuple[Optional[str], bool]:
        """Initiate agent call via partner API. Returns (session_id, success)."""
        try:
            outbound_rule_name = _outbound_rule_name(assistant_type)
            rule_id = child_account.get_rule_id(outbound_rule_name)
            if not rule_id:
                task.call_result = f"Outbound rule '{outbound_rule_name}' not configured"
                return None, False

            caller_id = None

            # 1. Task-level caller_id
            if task.caller_id:
                if child_account.phone_numbers:
                    for phone in child_account.phone_numbers:
                        if phone.phone_number == task.caller_id and phone.is_active:
                            caller_id = task.caller_id
                            break

            # 2. AgentConfig.default_caller_id
            if not caller_id and agent_contact:
                agent_cfg = db.query(AgentConfig).filter(
                    AgentConfig.id == agent_contact.agent_config_id
                ).first()
                if agent_cfg and agent_cfg.default_caller_id:
                    if child_account.phone_numbers:
                        for phone in child_account.phone_numbers:
                            if phone.phone_number == agent_cfg.default_caller_id and phone.is_active:
                                caller_id = agent_cfg.default_caller_id
                                logger.info(f"   📞 Using agent default_caller_id: {caller_id}")
                                break

            # 3. First active number (fallback)
            if not caller_id and child_account.phone_numbers:
                for phone in child_account.phone_numbers:
                    if phone.is_active:
                        caller_id = phone.phone_number
                        break
            if not caller_id:
                task.call_result = "No active phone numbers"
                return None, False

            service = get_voximplant_partner_service()
            result = await service.start_outbound_call(
                child_account_id=child_account.vox_account_id,
                child_api_key=child_account.vox_api_key,
                rule_id=int(rule_id),
                phone_number=agent_contact.phone,
                assistant_id=assistant_id,
                caller_id=caller_id,
                contact_name=agent_contact.name or "",
                task_title=task.title or "",
                task_description=task.description or "",
                custom_greeting=task.custom_greeting or "",
                timezone=DEFAULT_TIMEZONE,
                assistant_type=assistant_type,
            )

            if result.get("success"):
                return result.get("call_session_history_id"), True
            else:
                task.call_result = f"Partner API error: {result.get('error', 'Unknown')}"
                return None, False
        except Exception as e:
            task.call_result = f"Partner API exception: {str(e)}"
            return None, False

    async def _agent_call_via_legacy(
        self, task, agent_contact, user, assistant_id, assistant_name, assistant_type, db
    ) -> Tuple[Optional[str], bool]:
        """Initiate agent call via legacy API. Returns (session_id, success)."""
        try:
            voximplant_config = user.get_voximplant_config()
            if not voximplant_config:
                task.call_result = "No Voximplant settings"
                return None, False

            final_assistant_id = assistant_id
            if assistant_type == "gemini":
                final_assistant_id = f"gemini_{assistant_id}"

            script_custom_data = json.dumps({
                "phone_number": agent_contact.phone,
                "assistant_id": final_assistant_id,
                "caller_id": voximplant_config["caller_id"],
                "task_title": task.title or "",
                "task_description": task.description or "",
                "contact_name": agent_contact.name or "",
                "custom_greeting": task.custom_greeting or "",
                "timezone": DEFAULT_TIMEZONE,
            }, ensure_ascii=False)

            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    VOXIMPLANT_API_URL,
                    data={
                        "account_id": voximplant_config["account_id"],
                        "api_key": voximplant_config["api_key"],
                        "rule_id": voximplant_config["rule_id"],
                        "script_custom_data": script_custom_data,
                    }
                )
                response_data = response.json()

                if response.status_code == 200 and response_data.get("result") == 1:
                    raw = response_data.get("call_session_history_id")
                    session_id = raw[0] if isinstance(raw, list) and raw else raw
                    return session_id, True
                else:
                    error_msg = response_data.get("error", {}).get("msg", "Unknown error")
                    task.call_result = f"Voximplant error: {error_msg}"
                    return None, False
        except Exception as e:
            task.call_result = f"Legacy API exception: {str(e)}"
            return None, False

    async def execute_task(self, task: Task, db: Session):
        """
        Выполнение конкретной задачи (инициация звонка).

        ✅ v4.0: Выбор интеграции:
            1. Проверяем VoximplantChildAccount (НОВАЯ партнёрская интеграция)
            2. Fallback на user.get_voximplant_config() (СТАРАЯ интеграция)
        
        Args:
            task: Задача для выполнения
            db: Сессия БД
        """
        try:
            if not self._claim_task(db, task):
                return
            logger.info(f"[TASK-SCHEDULER] 🚀 Executing task {task.id}: {task.title}")

            # Обновляем статус на PENDING
            task.status = TaskStatus.PENDING
            task.call_started_at = datetime.utcnow()
            db.commit()
            
            # Получаем контакт
            contact = db.query(Contact).filter(Contact.id == task.contact_id).first()
            if not contact:
                logger.error(f"[TASK-SCHEDULER] Contact not found for task {task.id}")
                task.status = TaskStatus.FAILED
                task.call_result = "Contact not found"
                db.commit()
                return
            
            # Получаем пользователя через relationship
            user = contact.user
            if not user:
                logger.error(f"[TASK-SCHEDULER] User not found for contact {contact.id}")
                task.status = TaskStatus.FAILED
                task.call_result = "User not found"
                db.commit()
                return
            
            # Получаем информацию об ассистенте
            assistant_id, assistant_name, assistant_type = self._get_assistant_info(task, db)
            
            if not assistant_id or not assistant_type:
                logger.error(f"[TASK-SCHEDULER] No valid assistant found for task {task.id}")
                task.status = TaskStatus.FAILED
                task.call_result = "Assistant not found"
                db.commit()
                return

            # =====================================================================
            # ✅ v3.0: PreCall убран из обычных задач — Voksy AI Agent работает
            # только через agent tasks (execute_agent_task). Для обычных Task'ов
            # PreCall не нужен.
            # =====================================================================

            # =====================================================================
            # ✅ v4.0: ВЫБОР ИНТЕГРАЦИИ
            # =====================================================================
            
            # Проверяем наличие партнёрской интеграции (VoximplantChildAccount)
            child_account: Optional[VoximplantChildAccount] = None
            
            # Используем backref relationship
            if hasattr(user, 'voximplant_child_account') and user.voximplant_child_account:
                child_account = user.voximplant_child_account
            
            # Определяем какую интеграцию использовать
            sip_number = self._sip_number_for(user, task, assistant_type, db)
            if sip_number is not None:
                # ✅ Собственный SIP-шлюз (Asterisk + мост)
                logger.info(f"[TASK-SCHEDULER] 📞 Using SIP GATEWAY integration (number {sip_number.phone_number})")
                await self._execute_via_sip_gateway(
                    task=task,
                    contact=contact,
                    sip_number=sip_number,
                    assistant_id=assistant_id,
                    assistant_type=assistant_type,
                    db=db
                )
            elif child_account and child_account.can_make_outbound_calls:
                # ✅ НОВАЯ партнёрская интеграция
                logger.info(f"[TASK-SCHEDULER] 🆕 Using PARTNER integration (VoximplantChildAccount)")
                await self._execute_via_partner_api(
                    task=task,
                    contact=contact,
                    child_account=child_account,
                    assistant_id=assistant_id,
                    assistant_name=assistant_name,
                    assistant_type=assistant_type,
                    db=db
                )
            elif user.has_voximplant_config():
                # ✅ LEGACY интеграция (fallback)
                logger.info(f"[TASK-SCHEDULER] 📦 Using LEGACY integration (user.get_voximplant_config)")
                await self._execute_via_legacy_api(
                    task=task,
                    contact=contact,
                    user=user,
                    assistant_id=assistant_id,
                    assistant_name=assistant_name,
                    assistant_type=assistant_type,
                    db=db
                )
            else:
                # ❌ Нет конфигурации
                logger.error(f"[TASK-SCHEDULER] ❌ No Voximplant configuration found for user {user.id}")
                task.status = TaskStatus.FAILED
                task.call_result = "No Voximplant configuration found. Please configure telephony in Settings or connect Partner integration."
                db.commit()
            
        except Exception as e:
            logger.error(f"[TASK-SCHEDULER] Error executing task {task.id}: {e}", exc_info=True)
            
            # Помечаем задачу как failed
            try:
                task.status = TaskStatus.FAILED
                task.call_result = f"Internal error: {str(e)}"
                db.commit()
            except Exception as commit_error:
                logger.error(f"[TASK-SCHEDULER] Failed to update task status: {commit_error}")
    
    async def _execute_via_partner_api(
        self,
        task: Task,
        contact: Contact,
        child_account: VoximplantChildAccount,
        assistant_id: str,
        assistant_name: str,
        assistant_type: str,
        db: Session
    ):
        """
        ✅ v4.0: Выполнение звонка через НОВУЮ партнёрскую интеграцию.
        
        Использует VoximplantPartnerService для запуска звонка.
        """
        try:
            logger.info(f"[TASK-SCHEDULER] 🆕 PARTNER API CALL")
            logger.info(f"   Contact: {contact.name or contact.phone}")
            logger.info(f"   Assistant: {assistant_name} ({assistant_type})")
            logger.info(f"   Task: {task.title}")
            if task.custom_greeting:
                logger.info(f"   💬 Custom Greeting: {task.custom_greeting[:80]}...")
            
            # Сценарий исходящего: общий outbound_crm для провайдеров, которые он
            # умеет, и свой сценарий у каскада и Fish (см. _outbound_rule_name).
            rule_name = _outbound_rule_name(assistant_type)
            rule_id = child_account.get_rule_id(rule_name)

            if not rule_id:
                logger.error(f"[TASK-SCHEDULER] ❌ Rule '{rule_name}' not found in child account")
                logger.error(f"   Available rules: {list(child_account.vox_rule_ids.keys()) if child_account.vox_rule_ids else 'None'}")
                task.status = TaskStatus.FAILED
                task.call_result = (
                    f"Outbound rule '{rule_name}' not configured. Run the matching admin "
                    f"endpoint (/api/telephony/admin/setup-crm-rules for outbound_crm, "
                    f"/admin/setup-fish-scenarios or /admin/setup-cascade-scenarios for "
                    f"provider rules) to create it."
                )
                db.commit()
                return

            # Активный агент пользователя: его default_caller_id служит запасным
            # номером, а после успешного старта звонка — ключом для PostCall.
            # Читать эту переменную ДО присваивания (как было раньше) нельзя:
            # любая задача без явного task.caller_id падала с UnboundLocalError.
            agent_config = db.query(AgentConfig).filter(
                AgentConfig.user_id == contact.user_id,
                AgentConfig.is_active == True
            ).first()

            # ✅ v4.1: Выбор caller_id — из задачи, агента или автоматически
            caller_id = None

            # 1. Если в задаче указан конкретный caller_id — используем его
            if task.caller_id:
                caller_id_valid = False
                if child_account.phone_numbers:
                    for phone in child_account.phone_numbers:
                        if phone.phone_number == task.caller_id and phone.is_active:
                            caller_id = task.caller_id
                            caller_id_valid = True
                            logger.info(f"   ✅ Using task-specified caller_id: {caller_id}")
                            break

                if not caller_id_valid:
                    logger.warning(f"[TASK-SCHEDULER] ⚠️ Task caller_id '{task.caller_id}' is not active or not found")
                    logger.warning(f"   Falling back to agent/auto-select...")

            # 2. AgentConfig.default_caller_id (если есть активный агент)
            if not caller_id and agent_config and agent_config.default_caller_id:
                if child_account.phone_numbers:
                    for phone in child_account.phone_numbers:
                        if phone.phone_number == agent_config.default_caller_id and phone.is_active:
                            caller_id = agent_config.default_caller_id
                            logger.info(f"   📞 Using agent default_caller_id: {caller_id}")
                            break

            # 3. Если caller_id не указан или не валиден — берём первый активный
            if not caller_id:
                if child_account.phone_numbers:
                    for phone in child_account.phone_numbers:
                        if phone.is_active:
                            caller_id = phone.phone_number
                            logger.info(f"   📞 Auto-selected caller_id: {caller_id}")
                            break

            # 4. Если вообще нет активных номеров — ошибка
            if not caller_id:
                logger.error(f"[TASK-SCHEDULER] ❌ No active phone numbers for caller_id")
                task.status = TaskStatus.FAILED
                task.call_result = "No active phone numbers available for caller ID. Check that your phone numbers are not expired."
                db.commit()
                return
            
            logger.info(f"   Rule ID: {rule_id}")
            logger.info(f"   Caller ID: {caller_id}")
            
            # Вызываем VoximplantPartnerService
            service = get_voximplant_partner_service()
            
            result = await service.start_outbound_call(
                child_account_id=child_account.vox_account_id,
                child_api_key=child_account.vox_api_key,
                rule_id=int(rule_id),
                phone_number=contact.phone,
                assistant_id=assistant_id,
                caller_id=caller_id,
                # ✅ v3.1: CRM контекст
                contact_name=contact.name or "",
                task_title=task.title or "",
                task_description=task.description or "",
                custom_greeting=task.custom_greeting or "",
                timezone=DEFAULT_TIMEZONE,
                assistant_type=assistant_type
            )
            
            if result.get("success"):
                call_session_id = result.get("call_session_history_id")
                
                task.status = TaskStatus.COMPLETED
                task.call_completed_at = datetime.utcnow()
                task.call_session_id = str(call_session_id) if call_session_id else None
                task.call_result = f"Call initiated successfully via Partner API. Session ID: {call_session_id}"
                
                logger.info(f"[TASK-SCHEDULER] ✅ Task {task.id} completed successfully (Partner API)")
                logger.info(f"   Call session ID: {call_session_id}")

                # ✅ v5.0: Launch PostCall if agent is active (agent_config найден выше)
                if agent_config and task.pre_call_response_id:
                    user = db.query(User).filter(User.id == contact.user_id).first()
                    if user and user.openai_api_key:
                        spawn(
                            PostCallOrchestrator.poll_and_run(
                                task_id=str(task.id),
                                agent_config_id=str(agent_config.id),
                                user_openai_key=user.openai_api_key
                            )
                        )
                        logger.info(f"[TASK-SCHEDULER] 🤖 PostCall polling started for task {task.id}")
            else:
                error_msg = result.get("error", "Unknown error")
                task.status = TaskStatus.FAILED
                task.call_result = f"Partner API error: {error_msg}"

                logger.error(f"[TASK-SCHEDULER] ❌ Partner API error for task {task.id}: {error_msg}")

            db.commit()
            
        except Exception as e:
            logger.error(f"[TASK-SCHEDULER] Partner API exception: {e}", exc_info=True)
            task.status = TaskStatus.FAILED
            task.call_result = f"Partner API exception: {str(e)}"
            db.commit()
    
    async def _execute_via_legacy_api(
        self,
        task: Task,
        contact: Contact,
        user: User,
        assistant_id: str,
        assistant_name: str,
        assistant_type: str,
        db: Session
    ):
        """
        ✅ v4.0: Выполнение звонка через СТАРУЮ (Legacy) интеграцию.
        
        Использует прямой вызов Voximplant API с настройками из user модели.
        Это оригинальный код из v3.4, вынесенный в отдельный метод.
        """
        try:
            logger.info(f"[TASK-SCHEDULER] 📦 LEGACY API CALL")
            logger.info(f"   Contact: {contact.name or contact.phone}")
            logger.info(f"   Assistant: {assistant_name} ({assistant_type})")
            logger.info(f"   Task: {task.title}")
            if task.custom_greeting:
                logger.info(f"   💬 Custom Greeting: {task.custom_greeting[:80]}...")
            
            # Получаем настройки Voximplant из user модели
            voximplant_config = user.get_voximplant_config()
            
            if not voximplant_config:
                logger.error(f"[TASK-SCHEDULER] ❌ User {user.id} has no Voximplant settings")
                task.status = TaskStatus.FAILED
                task.call_result = "User has no Voximplant settings. Please configure in Settings."
                db.commit()
                return
            
            # Для Gemini добавляем префикс к assistant_id
            final_assistant_id = assistant_id
            if assistant_type == "gemini":
                final_assistant_id = f"gemini_{assistant_id}"
            
            # Формируем script_custom_data с контекстом задачи
            script_custom_data_dict = {
                "phone_number": contact.phone,
                "assistant_id": final_assistant_id,
                "caller_id": voximplant_config["caller_id"],
                # Контекст задачи
                "task_title": task.title or "",
                "task_description": task.description or "",
                "contact_name": contact.name or "",
                # Персонализированное приветствие
                "custom_greeting": task.custom_greeting or "",
                # Timezone
                "timezone": DEFAULT_TIMEZONE
            }
            
            logger.info(f"[TASK-SCHEDULER] 📦 Script custom data:")
            logger.info(f"   phone_number: {script_custom_data_dict['phone_number']}")
            logger.info(f"   assistant_id: {script_custom_data_dict['assistant_id']}")
            logger.info(f"   caller_id: {script_custom_data_dict['caller_id']}")
            logger.info(f"   task_title: {script_custom_data_dict['task_title']}")
            logger.info(f"   contact_name: {script_custom_data_dict['contact_name']}")
            if script_custom_data_dict['custom_greeting']:
                logger.info(f"   💬 custom_greeting: {script_custom_data_dict['custom_greeting'][:80]}...")
            
            script_custom_data = json.dumps(script_custom_data_dict, ensure_ascii=False)
            
            # Отправляем запрос в Voximplant API
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    VOXIMPLANT_API_URL,
                    data={
                        "account_id": voximplant_config["account_id"],
                        "api_key": voximplant_config["api_key"],
                        "rule_id": voximplant_config["rule_id"],
                        "script_custom_data": script_custom_data
                    }
                )
                
                response_data = response.json()
                
                logger.info(f"[TASK-SCHEDULER] Voximplant API response: {response_data}")
                
                if response.status_code == 200 and response_data.get("result") == 1:
                    # Успешно запущен звонок
                    call_session_raw = response_data.get("call_session_history_id")
                    
                    if isinstance(call_session_raw, list):
                        call_session_id = call_session_raw[0] if call_session_raw else None
                    else:
                        call_session_id = call_session_raw
                    
                    task.status = TaskStatus.COMPLETED
                    task.call_completed_at = datetime.utcnow()
                    task.call_session_id = str(call_session_id) if call_session_id else None
                    task.call_result = f"Call initiated successfully via Legacy API. Session ID: {call_session_id}"

                    logger.info(f"[TASK-SCHEDULER] ✅ Task {task.id} completed successfully (Legacy API)")
                    logger.info(f"   Call session ID: {call_session_id}")

                    # ✅ v5.0: Launch PostCall if agent is active
                    agent_config = db.query(AgentConfig).filter(
                        AgentConfig.user_id == user.id,
                        AgentConfig.is_active == True
                    ).first()
                    if agent_config and task.pre_call_response_id:
                        if user.openai_api_key:
                            spawn(
                                PostCallOrchestrator.poll_and_run(
                                    task_id=str(task.id),
                                    agent_config_id=str(agent_config.id),
                                    user_openai_key=user.openai_api_key
                                )
                            )
                            logger.info(f"[TASK-SCHEDULER] 🤖 PostCall polling started for task {task.id}")
                else:
                    # Ошибка от Voximplant
                    error_msg = response_data.get("error", {}).get("msg", "Unknown Voximplant error")
                    error_code = response_data.get("error", {}).get("code", "N/A")
                    
                    task.status = TaskStatus.FAILED
                    task.call_result = f"Voximplant error [{error_code}]: {error_msg}"
                    
                    logger.error(f"[TASK-SCHEDULER] ❌ Voximplant error for task {task.id}")
                    logger.error(f"   Error code: {error_code}")
                    logger.error(f"   Error message: {error_msg}")
                
                db.commit()
                
        except httpx.TimeoutException as e:
            logger.error(f"[TASK-SCHEDULER] Timeout calling Voximplant API: {e}")
            task.status = TaskStatus.FAILED
            task.call_result = f"Timeout error: Request to Voximplant took too long"
            db.commit()
            
        except httpx.RequestError as e:
            logger.error(f"[TASK-SCHEDULER] Network error calling Voximplant API: {e}")
            task.status = TaskStatus.FAILED
            task.call_result = f"Network error: {str(e)}"
            db.commit()
            
        except json.JSONDecodeError as e:
            logger.error(f"[TASK-SCHEDULER] Invalid JSON response from Voximplant: {e}")
            task.status = TaskStatus.FAILED
            task.call_result = f"Invalid response from Voximplant API"
            db.commit()
        
        except Exception as e:
            logger.error(f"[TASK-SCHEDULER] Legacy API exception: {e}", exc_info=True)
            task.status = TaskStatus.FAILED
            task.call_result = f"Legacy API exception: {str(e)}"
            db.commit()


# Глобальный экземпляр планировщика
_task_scheduler: Optional[TaskScheduler] = None


async def start_task_scheduler(check_interval: int = 30):
    """
    Запуск планировщика задач.
    
    Args:
        check_interval: Интервал проверки в секундах
    """
    global _task_scheduler
    
    if _task_scheduler is not None:
        logger.warning("[TASK-SCHEDULER] Already running")
        return
    
    _task_scheduler = TaskScheduler(check_interval=check_interval)
    
    try:
        await _task_scheduler.start()
    except Exception as e:
        logger.error(f"[TASK-SCHEDULER] Fatal error: {e}", exc_info=True)
        _task_scheduler = None


def stop_task_scheduler():
    """Остановка планировщика задач"""
    global _task_scheduler
    
    if _task_scheduler is not None:
        _task_scheduler.stop()
        _task_scheduler = None
