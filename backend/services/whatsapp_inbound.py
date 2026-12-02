"""
Обработка webhook'ов WhatsApp-шлюза (Evolution API) — фоновый loop.

POST /api/whatsapp/webhook/{account_id} проверяет секрет и отдаёт payload
сюда через background_loop.submit (синхронные запросы к БД не должны стопорить
звонки в основном loop'е воркера).

События:
  connection.update — номер подключился (state=open) / вышел (close + 401/403);
  messages.upsert   — сообщение в личном чате:
    • fromMe (написано с телефона владельца или нашей отправкой) — в тред как
      outbound, оркестратор не зовём; наши отправки отсекаются по wa_message_id;
      сообщение владельца (sent_by='owner') ставит паузу агента с клиентом
      (agent_pause, длительность — account.owner_pause_minutes);
    • входящее — в тред, вложение распознаётся (agent_media_service), затем
      через account.reply_delay_seconds чат отдаётся оркестратору (handle_inbound_whatsapp)
      одним прогоном на серию сообщений: прогон запускает только задача
      последнего входящего, а атомарный claim по last_dispatched_at исключает
      двойной запуск при нескольких gunicorn-воркерах.
"""

import asyncio
import base64
from datetime import datetime, timedelta
from typing import Any, Dict

from backend.core.config import settings
from backend.core.logging import get_logger
from backend.db.session import SessionLocal
from backend.services import agent_pause
from backend.services import whatsapp_service as wa

logger = get_logger(__name__)

# Пауза перед ответом: клиент часто пишет серией коротких сообщений. Значение
# по умолчанию; у каждого номера своя настройка reply_delay_seconds (с 01.12.2026 — 5 с: владелец
# хочет первый ответ за ~10 секунд, а не через минуты).
DEBOUNCE_SECONDS = 5

# Автоответ WhatsApp Business («Приветствие», «Нет на месте», приветствие рекламы Click-to-WhatsApp)
# приходит с телефона владельца как fromMe — раньше это считалось «владелец ответил сам» и ставило бота
# на паузу 30 минут: новый клиент из рекламы получал приветствие и больше ничего (01.12.2026).
# Автоответ = ушёл в первые AUTO_REPLY_SECONDS после сообщения клиента (человек так быстро не прочитает
# и не напишет) или тот же текст уже уходил с телефона в другие чаты (шаблон).
AUTO_REPLY_SECONDS = 12
AUTO_TEMPLATE_MIN_LEN = 20
# Приветствие рекламы, написанное раньше первого сообщения клиента (клиент открыл чат и печатал).
GREETING_BEFORE_SECONDS = 600
AD_MARK = "[Клиент пришёл из рекламы"

# Причины закрытия, после которых нужен новый QR (вышли с телефона/бан).
LOGGED_OUT_CODES = {401, 403, 402, 406}

# Старше этого входящие только сохраняются, без ответа (досинхронизация
# истории после подключения/перезапуска шлюза приходит тем же messages.upsert).
STALE_AFTER = timedelta(hours=12)

# Ссылки на фоновые задачи: asyncio держит задачи слабыми ссылками.
_TASKS: set = set()


async def handle_webhook(account_id: str, payload: Dict[str, Any]) -> None:
    event = (payload.get("event") or "").lower().replace("_", ".")
    data = payload.get("data")
    try:
        if event == "connection.update":
            _on_connection(account_id, data if isinstance(data, dict) else {})
        elif event == "messages.upsert":
            items = data if isinstance(data, list) else [data]
            for item in items:
                await _on_message(account_id, item)
    except Exception as e:
        logger.error(f"[WA-IN] webhook {event} for account {account_id} failed: {e}", exc_info=True)


def _on_connection(account_id: str, data: dict) -> None:
    from backend.models.agent_whatsapp import AgentWhatsAppAccount

    state = data.get("state")
    db = SessionLocal()
    try:
        account = db.query(AgentWhatsAppAccount).filter(AgentWhatsAppAccount.id == account_id).first()
        if not account:
            return
        if state == "open":
            jid = data.get("wuid") or account.wa_jid
            account.status = "connected"
            account.wa_jid = jid
            account.wa_phone = wa.jid_phone(jid or "") or account.wa_phone
            account.wa_name = data.get("profileName") or account.wa_name
            account.last_error = None
            if account.connected_at is None:
                account.connected_at = datetime.utcnow()
            logger.info(f"[WA-IN] account {account_id} connected as {account.wa_phone}")
        elif state == "close":
            try:
                reason = int(data.get("statusReason") or 0)
            except (TypeError, ValueError):
                reason = 0
            if reason in LOGGED_OUT_CODES and account.status == "connected":
                account.status = "disconnected"
                account.last_error = f"logged_out:{reason}"
                logger.warning(f"[WA-IN] account {account_id} logged out (reason {reason})")
        db.commit()
    finally:
        db.close()


def _new_contact(db, account, chat):
    from backend.models.agent_contact import AgentContact
    contact = AgentContact(
        agent_config_id=account.agent_config_id,
        user_id=account.user_id,
        phone=("+" + chat.phone) if chat.phone else f"wa:{chat.remote_jid.split('@')[0]}",
        name=chat.push_name,
        status="new",
        source="whatsapp",
    )
    db.add(contact)
    db.flush()
    logger.info(f"[WA-IN] 🆕 AgentContact {contact.id} for WhatsApp {chat.phone or chat.remote_jid}")
    return contact


def looks_automatic(db, account, chat, msg: dict) -> bool:
    """Сообщение «с телефона владельца» — на самом деле автоответ WhatsApp Business / рекламы."""
    from backend.models.agent_whatsapp import AgentWhatsAppMessage as M
    ts = msg.get("ts")
    try:
        last_in = (db.query(M.sent_at, M.created_at).filter(M.chat_id == chat.id, M.direction == "inbound")
                   .order_by(M.created_at.desc()).first())
        if last_in is not None and ts is not None:
            base = last_in[0] or last_in[1]
            if base is not None:
                if getattr(base, "tzinfo", None) is not None:
                    base = base.replace(tzinfo=None)
                delta = (ts - base).total_seconds()
                if -2 <= delta <= AUTO_REPLY_SECONDS:
                    return True
                # Приветствие пришло ПОЗЖЕ сообщения клиента, но написано раньше него (приветствие рекламы
                # показывается клиенту при открытии чата): владелец не мог ответить на сообщение, которого
                # ещё не было. Только первое «наше» сообщение чата (02.12.2026).
                if -GREETING_BEFORE_SECONDS <= delta < -2:
                    has_out = db.query(M.id).filter(M.chat_id == chat.id, M.direction == "outbound").first()
                    if has_out is None:
                        return True
        text = (msg.get("raw_text") or msg.get("text") or "").strip()
        if len(text) >= AUTO_TEMPLATE_MIN_LEN:
            others = (db.query(M.chat_id).filter(M.account_id == account.id, M.direction == "outbound",
                                                 M.sent_by.in_(("owner", "auto")), M.body == text,
                                                 M.chat_id != chat.id,
                                                 M.created_at >= datetime.utcnow() - timedelta(days=30))
                      .distinct().limit(2).all())
            if len(others) >= 2:
                return True
    except Exception as e:
        db.rollback()
        logger.warning(f"[WA-IN] auto-reply check: {e}")
    return False


UNKNOWN_NOTICE_DELAY = 12


def _notify_unknown_sender(account_id: str, chat_id: str) -> None:
    """Новый номер написал, а бот молчит (режим «только знакомым») — владельцу одно сообщение на чат."""
    async def run():
        from backend.models.agent_config import AgentConfig
        from backend.models.agent_whatsapp import AgentWhatsAppAccount, AgentWhatsAppChat
        from backend.services.owner_notifications import _send
        # Автоприветствие рекламы приходит с телефона через ~5 с после сообщения клиента и может показать,
        # что это клиент из рекламы (тогда бот ответит) — ждём его, а не пишем владельцу ложное «не ответил».
        await asyncio.sleep(UNKNOWN_NOTICE_DELAY)
        db = SessionLocal()
        try:
            acc = db.query(AgentWhatsAppAccount).filter(AgentWhatsAppAccount.id == account_id).first()
            chat = db.query(AgentWhatsAppChat).filter(AgentWhatsAppChat.id == chat_id).first()
            agent = db.query(AgentConfig).filter(AgentConfig.id == acc.agent_config_id).first() if acc else None
            if not (acc and chat and agent) or chat.agent_contact_id is not None:
                return
            who = ("+" + chat.phone) if chat.phone else (chat.push_name or "новый номер")
            await _send(agent, db, f"💬 В WhatsApp написал новый человек ({who}{', ' + chat.push_name if chat.push_name and chat.phone else ''}). "
                                   "Бот не ответил: в настройках WhatsApp выбрано «Отвечать только знакомым». "
                                   "Ответьте сами в Инбоксе («Без карточки») или включите ответы всем новым.")
        except Exception as e:
            logger.warning(f"[WA-IN] unknown sender notice: {e}")
        finally:
            db.close()
    try:
        task = asyncio.get_running_loop().create_task(run())
        _TASKS.add(task)
        task.add_done_callback(_TASKS.discard)
    except RuntimeError:
        pass


def _claim_agent_echo(db, chat, wa_message_id: str) -> bool:
    """
    Эхо отправки агента, у которой шлюз не вернул id сообщения: недавняя
    outbound-строка агента без wa_message_id в этом чате. Получает id и не
    считается сообщением владельца (иначе агент поставил бы паузу сам себе).
    """
    from backend.models.agent_whatsapp import AgentWhatsAppMessage
    row = db.query(AgentWhatsAppMessage).filter(
        AgentWhatsAppMessage.chat_id == chat.id,
        AgentWhatsAppMessage.direction == "outbound",
        AgentWhatsAppMessage.wa_message_id.is_(None),
        # sent_by не фильтруем: строка без id — всегда наша отправка (агент или
        # владелец из инбокса, ветка 0411-inbox); сообщения с телефона владельца
        # приходят уже с id и сюда не попадают.
        AgentWhatsAppMessage.created_at >= datetime.utcnow() - timedelta(minutes=2),
    ).order_by(AgentWhatsAppMessage.created_at.asc()).first()
    if row is None:
        return False
    row.wa_message_id = str(wa_message_id)
    return True


def _placeholder(msg: dict, processing: bool = True) -> str:
    from backend.services.agent_media_service import KIND_LABELS
    media = msg.get("media")
    if not media:
        return msg["text"]
    label = KIND_LABELS.get(media.get("kind") or "other", KIND_LABELS["other"])
    tail = " (обрабатывается…)" if processing else ""
    return ((msg.get("text") or "") + f"\n{label}{tail}").strip()


def _auto_body(msg: dict) -> str:
    """Тело автоответа для треда: строка рекламы (если есть) + текст приветствия."""
    return _placeholder(msg, processing=False)


def _store_auto(db, account, chat, body: str, wa_message_id, ts) -> None:
    """Автоответ WhatsApp Business / рекламы в тред (sent_by='auto', бот не на паузе). Время строки — время
    самого приветствия, если оно раньше (приветствие рекламы обрабатывается позже сообщения клиента, а в треде
    должно стоять до него). Тот же текст приветствия в этом чате за 30 мин — не дублируем."""
    from backend.models.agent_whatsapp import AgentWhatsAppMessage as M
    now = datetime.utcnow()
    tail = (body or "").split("\n")[-1].strip()
    if tail:
        recent = (db.query(M.body).filter(M.chat_id == chat.id, M.direction == "outbound", M.sent_by == "auto",
                                          M.created_at >= now - timedelta(minutes=30)).all())
        if any((b or "").strip().endswith(tail) for (b,) in recent):
            return
    row = wa.store_message(db, account, "outbound", body, chat=chat, agent_contact_id=chat.agent_contact_id,
                           wa_message_id=wa_message_id, sent_at=ts)
    row.sent_by = "auto"
    if ts is not None and now - timedelta(minutes=15) <= ts < now:
        row.created_at = ts


def _chat_ad_line(db, chat) -> str:
    """Строка «[Клиент пришёл из рекламы …]» с автоприветствия рекламы этого чата (или пусто)."""
    from backend.models.agent_whatsapp import AgentWhatsAppMessage as M
    row = (db.query(M.body).filter(M.chat_id == chat.id, M.direction == "outbound", M.sent_by == "auto",
                                   M.body.like(AD_MARK + "%"))
           .order_by(M.created_at.asc()).first())
    return (row[0] or "").split("\n")[0].strip() if row else ""


def _adopt_ad_lead(db, chat, ad: dict) -> list:
    """
    Чат оказался чатом из рекламы (карточка объявления на автоприветствии): входящие клиента, сохранённые
    без карточки (режим «только знакомым» — приветствие обработано позже сообщения), привязываются к
    клиенту, первое получает строку рекламы. Возвращает id привязанных строк.
    """
    from backend.models.agent_whatsapp import AgentWhatsAppMessage as M
    inbound = (db.query(M).filter(M.chat_id == chat.id, M.direction == "inbound")
               .order_by(M.created_at.asc()).all())
    adopted = []
    for m in inbound:
        if m.agent_contact_id is None:
            m.agent_contact_id = chat.agent_contact_id
            adopted.append(str(m.id))
    if inbound and not any((m.body or "").startswith(AD_MARK) for m in inbound):
        line = wa.ad_referral_text(ad)
        inbound[0].body = f"{line}\n{inbound[0].body or ''}".strip()
    return adopted


def _undo_greeting_pause(db, chat, contact_id, ts: datetime) -> bool:
    """
    Первое сообщение клиента из рекламы, а бот уже на паузе «владелец ответил»: единственное «наше»
    сообщение чата пришло с телефона незадолго до него — это автоприветствие рекламы без карточки
    объявления, а не ответ владельца. Строка → 'auto', пауза снимается. True — сняли.
    """
    from backend.models.agent_contact import AgentContact
    from backend.models.agent_whatsapp import AgentWhatsAppMessage as M
    outs = db.query(M).filter(M.chat_id == chat.id, M.direction == "outbound").limit(2).all()
    if len(outs) != 1 or outs[0].sent_by != "owner":
        return False
    ots = outs[0].sent_at or outs[0].created_at
    if ots is None or not (ts - timedelta(seconds=GREETING_BEFORE_SECONDS) <= ots
                           <= ts + timedelta(seconds=AUTO_REPLY_SECONDS)):
        return False
    outs[0].sent_by = "auto"
    contact = db.query(AgentContact).filter(AgentContact.id == contact_id).first()
    if contact is not None and contact.ai_pause_reason == "owner_message" and agent_pause.is_paused(contact):
        agent_pause.clear_pause(contact)
        logger.info(f"[WA-IN] chat {chat.id}: the 'owner reply' was the ad greeting — bot pause lifted")
        return True
    return False


def _schedule_dispatch(account_id: str, chat_id: str, contact_id: str, delay: float) -> None:
    async def run():
        from backend.services.agent_orchestrator import LEASE_WAIT_SECONDS
        await asyncio.sleep(delay)
        try:
            await dispatch_chat(account_id, chat_id, contact_id, wait_seconds=LEASE_WAIT_SECONDS)
        except Exception as e:
            logger.error(f"[WA-IN] dispatch of ad lead chat {chat_id} failed: {e}", exc_info=True)
    task = asyncio.get_running_loop().create_task(run())
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


def _latest_inbound_ts(db, chat):
    from backend.models.agent_whatsapp import AgentWhatsAppMessage as M
    row = (db.query(M.sent_at, M.created_at).filter(M.chat_id == chat.id, M.direction == "inbound")
           .order_by(M.created_at.desc()).first())
    return (row[0] or row[1]) if row else None


def _reply_allowed(account, ts: datetime) -> bool:
    """Отвечать ли на сообщение с таким временем: номер подключён, автоответ включён, не история."""
    now = datetime.utcnow()
    baseline = account.connected_at or account.created_at
    stale = ts < now - STALE_AFTER or (baseline is not None and ts < baseline - timedelta(minutes=2))
    return bool(account.auto_reply_enabled and account.is_connected() and not stale)


async def _on_message(account_id: str, item: dict) -> None:
    from backend.models.agent_whatsapp import AgentWhatsAppAccount, AgentWhatsAppChat

    msg = wa.parse_incoming(item)
    if msg is None or not msg.get("id"):
        return
    if msg["from_me"]:
        # Эхо нашей же отправки может обогнать коммит outbound-строки в
        # fn_whatsapp_send_message — даём ему записаться, чтобы не задвоить.
        await asyncio.sleep(5)

    db = SessionLocal()
    try:
        account = db.query(AgentWhatsAppAccount).filter(AgentWhatsAppAccount.id == account_id).first()
        if not account:
            return
        if wa.message_exists(db, account.agent_config_id, msg["id"]):
            return  # дубль webhook'а или наша же отправка

        chat = db.query(AgentWhatsAppChat).filter(
            AgentWhatsAppChat.account_id == account.id,
            AgentWhatsAppChat.remote_jid == msg["remote_jid"],
        ).first()
        new_chat = chat is None
        if chat is None:
            chat = AgentWhatsAppChat(
                account_id=account.id,
                remote_jid=msg["remote_jid"],
                phone=msg.get("phone"),
                created_via="send" if msg["from_me"] else "inbound",
            )
            db.add(chat)
            db.flush()
        if msg.get("phone") and not chat.phone:
            chat.phone = msg["phone"]
        if msg.get("push_name") and not msg["from_me"]:
            chat.push_name = msg["push_name"]
        if chat.agent_contact_id is None and chat.phone:
            contact = wa.match_contact_by_phone(db, account.agent_config_id, chat.phone)
            if contact:
                chat.agent_contact_id = contact.id

        # Сообщение с телефона владельца: в историю (агент увидит его после
        # паузы) и пауза агента с этим клиентом во всех каналах.
        if msg["from_me"]:
            if _claim_agent_echo(db, chat, msg["id"]):
                db.commit()
                return
            ad = msg.get("ad")
            if ad or looks_automatic(db, account, chat, msg):
                # Автоответ WhatsApp Business / рекламы: в историю, но бот НЕ встаёт на паузу.
                # С карточкой объявления (02.12.2026, «Реклама в Instagram» над «Здравствуйте! Чем мы можем
                # вам помочь?») — это всегда автоприветствие рекламы Click-to-WhatsApp: руками карточку не
                # прикрепить. Раньше такое приветствие считалось ответом владельца: бот вставал на паузу
                # 30 мин или (режим «только знакомым») сообщение клиента без карточки оставалось без ответа.
                adopted = []
                if ad:
                    if chat.agent_contact_id is None:
                        chat.agent_contact_id = _new_contact(db, account, chat).id
                    adopted = _adopt_ad_lead(db, chat, ad)
                _store_auto(db, account, chat, _auto_body(msg), msg["id"], msg["ts"])
                db.commit()
                logger.info(f"[WA-IN] auto-reply of the business app in chat {chat.id}"
                            f"{' (ad greeting)' if ad else ''} — bot not paused")
                if adopted and _reply_allowed(account, _latest_inbound_ts(db, chat) or msg["ts"]):
                    logger.info(f"[WA-IN] chat {chat.id}: client from an ad — {len(adopted)} message(s) to the bot")
                    _schedule_dispatch(str(account.id), str(chat.id), str(chat.agent_contact_id),
                                       agent_pause.reply_delay_seconds(account))
                return
            if chat.agent_contact_id is None and (account.reply_scope or "contacts") == "all":
                # Владелец сам начал чат: клиент заведён сразу, чтобы его ответ
                # не подхватил агент в обход паузы.
                chat.agent_contact_id = _new_contact(db, account, chat).id
            wa.store_message(
                db, account, "outbound", _placeholder(msg, processing=False),
                chat=chat, agent_contact_id=chat.agent_contact_id,
                wa_message_id=msg["id"], sent_at=msg["ts"],
            ).sent_by = "owner"
            agent_pause.on_owner_message(
                db, chat.agent_contact_id, agent_pause.owner_pause_minutes(account), msg["ts"],
            )
            db.commit()
            return

        contact_id = chat.agent_contact_id
        ad = msg.get("ad")
        from backend.models.agent_whatsapp import AgentWhatsAppMessage as _M
        first_inbound = new_chat or db.query(_M.id).filter(_M.chat_id == chat.id,
                                                           _M.direction == "inbound").first() is None
        ad_line = _chat_ad_line(db, chat) if (ad is None and first_inbound and not new_chat) else ""
        # Клиент из рекламы Click-to-WhatsApp — всегда клиент: отвечаем и в режиме «только знакомым»
        # (раньше такие лиды молча оставались без ответа). Реклама видна по карточке в его сообщении или по
        # уже пришедшему автоприветствию рекламы в этом чате.
        if contact_id is None and ((account.reply_scope or "contacts") == "all" or ad or ad_line):
            contact_id = _new_contact(db, account, chat).id
            chat.agent_contact_id = contact_id
        if ad is not None and first_inbound and contact_id:
            _undo_greeting_pause(db, chat, contact_id, msg["ts"])
        if ad is not None and ad.get("greeting") and first_inbound:
            # клиент увидел автоприветствие рекламы — в тред перед его сообщением (бот не здоровается дважды)
            _store_auto(db, account, chat, ad["greeting"], None, msg["ts"] - timedelta(seconds=1))
        if ad is not None and not first_inbound:
            msg = dict(msg, text=msg.get("raw_text") or msg["text"])   # строка рекламы — только у первого
        elif ad_line:
            msg = dict(msg, text=f"{ad_line}\n{msg['text']}".strip())

        row = wa.store_message(
            db, account, "inbound", _placeholder(msg),
            chat=chat, agent_contact_id=contact_id,
            wa_message_id=msg["id"], sent_at=msg["ts"],
        )
        db.commit()

        now = datetime.utcnow()
        # Живое сообщение пришло — номер точно подключён. Пропущенный webhook «open» (деплой, сбой шлюза)
        # раньше оставлял статус не «connected» навсегда, и бот молча сохранял сообщения без ответа.
        if not account.is_connected() and msg["ts"] >= now - timedelta(minutes=3):
            logger.warning(f"[WA-IN] account {account.id} status={account.status}, but a live message came — connected")
            account.status = "connected"
            account.last_error = None
            if account.connected_at is None:
                account.connected_at = now - timedelta(minutes=5)
            db.commit()
        # До первого подключения номера (история из телефона) — не отвечаем.
        baseline = account.connected_at or account.created_at
        stale = msg["ts"] < now - STALE_AFTER or (
            baseline is not None and msg["ts"] < baseline - timedelta(minutes=2)
        )
        if contact_id is None or stale or not account.auto_reply_enabled or not account.is_connected():
            if msg.get("media"):
                row.body = _placeholder(msg, processing=False)
                db.commit()
            if contact_id is None and new_chat and not stale and account.auto_reply_enabled:
                _notify_unknown_sender(str(account.id), str(chat.id))
            elif not stale and not account.is_connected():
                logger.warning(f"[WA-IN] account {account.id} status={account.status}: message stored, no reply")
            return

        task_args = (str(account.id), str(chat.id), str(contact_id), str(row.id), msg,
                     agent_pause.reply_delay_seconds(account))
    finally:
        db.close()

    task = asyncio.create_task(_process_and_dispatch(*task_args))
    _TASKS.add(task)
    task.add_done_callback(_TASKS.discard)


async def _process_and_dispatch(account_id: str, chat_id: str, contact_id: str,
                                msg_row_id: str, msg: dict,
                                delay_seconds: int = DEBOUNCE_SECONDS) -> None:
    # голосовое / фото распознаются ПАРАЛЛЕЛЬНО с паузой «клиент ещё пишет», а не перед ней
    if msg.get("media"):
        await asyncio.gather(_process_media(account_id, contact_id, msg_row_id, msg), asyncio.sleep(delay_seconds))
    else:
        await asyncio.sleep(delay_seconds)
    await _dispatch_if_latest(account_id, chat_id, contact_id, msg_row_id)


async def _process_media(account_id: str, contact_id: str, msg_row_id: str, msg: dict) -> None:
    """Вложение → AgentFile с распознанным текстом; тело сообщения в треде обновляется."""
    from backend.models.agent_config import AgentConfig
    from backend.models.agent_whatsapp import AgentWhatsAppAccount, AgentWhatsAppMessage
    from backend.models.user import User
    from backend.services import agent_media_service as media_svc

    media = msg["media"]
    db = SessionLocal()
    try:
        account = db.query(AgentWhatsAppAccount).filter(AgentWhatsAppAccount.id == account_id).first()
        row = db.query(AgentWhatsAppMessage).filter(AgentWhatsAppMessage.id == msg_row_id).first()
        if not account or not row:
            return
        agent = db.query(AgentConfig).filter(AgentConfig.id == account.agent_config_id).first()
        user = db.query(User).filter(User.id == account.user_id).first()
        allowed = bool(agent and agent.is_active and user)
        if allowed:
            try:
                allowed = user.has_agent_chat_access()
            except Exception:
                pass
        if not allowed:
            row.body = _placeholder(msg, processing=False)
            db.commit()
            return

        data, error = None, None
        b64 = media.get("base64")
        mime = media.get("mime")
        try:
            size = int(media.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if size and size > settings.AGENT_MEDIA_MAX_MB * 1024 * 1024:
            error = "file_too_large"
        elif not b64:
            got = await wa.get_media_base64(account.instance_name, msg["id"])
            if got:
                b64 = got.get("base64")
                mime = mime or got.get("mimetype")
        if b64 and not error:
            try:
                data = base64.b64decode(b64)
            except Exception:
                error = "download_failed"
        elif not error:
            error = "download_failed"

        try:
            file_row = await media_svc.process_inbound(
                db,
                user_id=account.user_id,
                agent_config_id=account.agent_config_id,
                agent_contact_id=contact_id,
                channel="whatsapp",
                external_message_id=msg["id"],
                data=data,
                filename=media.get("filename") or "",
                mime=mime,
                kind_hint=media.get("kind"),
                duration_hint=media.get("duration"),
                error=error,
            )
            row.body = media_svc.describe_for_prompt(file_row, caption=msg.get("text"), preview_chars=500)
            row.attachment_id = file_row.id
            db.commit()
        except Exception as e:
            logger.error(f"[WA-IN] media processing failed (msg {msg.get('id')}): {e}", exc_info=True)
            db.rollback()
            row = db.query(AgentWhatsAppMessage).filter(AgentWhatsAppMessage.id == msg_row_id).first()
            if row is not None:
                row.body = _placeholder(msg, processing=False) + " — не удалось обработать"
                db.commit()
    finally:
        db.close()


async def _dispatch_if_latest(account_id: str, chat_id: str, contact_id: str, msg_row_id: str) -> None:
    """Отдать серию входящих оркестратору — только из задачи последнего сообщения."""
    from backend.models.agent_whatsapp import AgentWhatsAppMessage

    db = SessionLocal()
    try:
        latest = db.query(AgentWhatsAppMessage).filter(
            AgentWhatsAppMessage.chat_id == chat_id,
            AgentWhatsAppMessage.direction == "inbound",
        ).order_by(AgentWhatsAppMessage.created_at.desc()).first()
        if latest is None or str(latest.id) != msg_row_id:
            return  # пришло новое сообщение — ответит его задача
    finally:
        db.close()
    # Клиент дописал, пока бот отвечал на прошлое сообщение: ждём конца того разбора (как Telegram/Instagram),
    # а не подметания через 1,5–2 мин.
    from backend.services.agent_orchestrator import LEASE_WAIT_SECONDS
    await dispatch_chat(account_id, chat_id, contact_id, wait_seconds=LEASE_WAIT_SECONDS)


async def dispatch_chat(account_id: str, chat_id: str, contact_id: str, wait_seconds: float = 0) -> bool:
    """
    Отдать оркестратору все ещё не переданные входящие чата одним прогоном.

    Ветка 1111-clean-system: сначала аренда клиента (contact_lease) — пока идёт
    прошлый разбор этого клиента, второй не запускаем (раньше клиент получал два
    ответа подряд). Не удалось — сообщения остаются непереданными, их подберёт
    sweep_unanswered(). Затем атомарный claim по last_dispatched_at (ровно один
    воркер). Возвращает True, если прогон состоялся.
    """
    from sqlalchemy import or_
    from backend.models.agent_whatsapp import AgentWhatsAppChat, AgentWhatsAppMessage
    from backend.services import contact_lease
    from backend.services.agent_orchestrator import handle_inbound_whatsapp

    db = SessionLocal()
    try:
        latest = db.query(AgentWhatsAppMessage).filter(
            AgentWhatsAppMessage.chat_id == chat_id,
            AgentWhatsAppMessage.direction == "inbound",
        ).order_by(AgentWhatsAppMessage.created_at.desc()).first()
        chat = db.query(AgentWhatsAppChat).filter(AgentWhatsAppChat.id == chat_id).first()
        if latest is None or chat is None:
            return False
        if chat.last_dispatched_at is not None and chat.last_dispatched_at >= latest.created_at:
            return False
        if not await contact_lease.acquire(db, contact_id, wait_seconds=wait_seconds):
            logger.info(f"[WA-IN] chat {chat_id}: идёт разбор этого клиента — ответим после него")
            return False
        if wait_seconds:
            # пока ждали, клиент мог дописать — берём серию целиком
            db.expire_all()
            latest = db.query(AgentWhatsAppMessage).filter(
                AgentWhatsAppMessage.chat_id == chat_id,
                AgentWhatsAppMessage.direction == "inbound",
            ).order_by(AgentWhatsAppMessage.created_at.desc()).first()
            chat = db.query(AgentWhatsAppChat).filter(AgentWhatsAppChat.id == chat_id).first()
        since = chat.last_dispatched_at
        claimed = db.query(AgentWhatsAppChat).filter(
            AgentWhatsAppChat.id == chat_id,
            or_(AgentWhatsAppChat.last_dispatched_at.is_(None),
                AgentWhatsAppChat.last_dispatched_at < latest.created_at),
        ).update({"last_dispatched_at": latest.created_at}, synchronize_session=False)
        db.commit()
        if not claimed:
            contact_lease.release(db, contact_id)
            return False

        q = db.query(AgentWhatsAppMessage).filter(
            AgentWhatsAppMessage.chat_id == chat_id,
            AgentWhatsAppMessage.direction == "inbound",
            AgentWhatsAppMessage.created_at <= latest.created_at,
        )
        if since is not None:
            q = q.filter(AgentWhatsAppMessage.created_at > since)
        parts = [m.body for m in q.order_by(AgentWhatsAppMessage.created_at.asc()).limit(20).all() if m.body]
    finally:
        db.close()

    try:
        text = "\n".join(parts).strip()
        if not text:
            return False
        logger.info(f"[WA-IN] {len(parts)} message(s) in chat {chat_id} → orchestrator")
        await handle_inbound_whatsapp(account_id, contact_id, text)
        return True
    finally:
        db = SessionLocal()
        try:
            contact_lease.release(db, contact_id)
        finally:
            db.close()


# Подметание: входящие, на которые разбор так и не запустился (деплой посреди 15-секундной
# паузы, разбор клиента был занят). Смотрим только свежие — старую историю не трогаем.
SWEEP_EVERY_SECONDS = 20
SWEEP_WINDOW = timedelta(minutes=30)
SWEEP_GRACE_SECONDS = 90   # сверх reply_delay_seconds: обычная задача и распознавание голосового успевают


def _unanswered_chats(now: datetime) -> list:
    from sqlalchemy import and_, func, or_
    from backend.models.agent_whatsapp import AgentWhatsAppAccount, AgentWhatsAppChat, AgentWhatsAppMessage
    db = SessionLocal()
    try:
        last_in = (
            db.query(AgentWhatsAppMessage.chat_id.label("chat_id"),
                     func.max(AgentWhatsAppMessage.created_at).label("last_at"))
            .filter(AgentWhatsAppMessage.direction == "inbound",
                    AgentWhatsAppMessage.created_at > now - SWEEP_WINDOW)
            .group_by(AgentWhatsAppMessage.chat_id)
            .subquery()
        )
        rows = (
            db.query(AgentWhatsAppChat, AgentWhatsAppAccount, last_in.c.last_at)
            .join(last_in, last_in.c.chat_id == AgentWhatsAppChat.id)
            .join(AgentWhatsAppAccount, AgentWhatsAppAccount.id == AgentWhatsAppChat.account_id)
            .filter(
                AgentWhatsAppChat.agent_contact_id.isnot(None),
                AgentWhatsAppAccount.auto_reply_enabled.is_(True),
                or_(AgentWhatsAppChat.last_dispatched_at.is_(None),
                    AgentWhatsAppChat.last_dispatched_at < last_in.c.last_at),
            )
            .all()
        )
        out = []
        for chat, account, last_at in rows:
            if not account.is_connected():
                continue
            baseline = account.connected_at or account.created_at
            if baseline is not None and last_at < baseline - timedelta(minutes=2):
                continue
            wait = agent_pause.reply_delay_seconds(account) + SWEEP_GRACE_SECONDS
            if (now - last_at).total_seconds() < wait:
                continue
            out.append((str(account.id), str(chat.id), str(chat.agent_contact_id)))
        return out
    finally:
        db.close()


# Разбор начался, но оборвался (деплой посреди разбора, сбой модели): чат помечен «передан», а ответа нет —
# такие сообщения подметание раньше не видело, клиент оставался без ответа навсегда (01.12.2026).
LOST_RUN_AFTER = timedelta(minutes=3)
_RETRIED: set = set()


def _lost_runs(now: datetime) -> list:
    """Чаты, где разбор последнего сообщения клиента начался и не закончился (строка разбора «calling»
    дольше LOST_RUN_AFTER или её нет вовсе) и ответа после сообщения нет. Повтор — один раз на сообщение:
    last_dispatched_at откатывается к последнему ответу, сам разбор — dispatch_chat."""
    from sqlalchemy import func, or_
    from backend.models.agent_call import AgentCall
    from backend.models.agent_contact import AgentContact
    from backend.models.agent_whatsapp import AgentWhatsAppAccount, AgentWhatsAppChat, AgentWhatsAppMessage as M
    db = SessionLocal()
    out = []
    try:
        last_in = (db.query(M.chat_id.label("chat_id"), func.max(M.created_at).label("last_at"))
                   .filter(M.direction == "inbound", M.created_at > now - SWEEP_WINDOW,
                           M.created_at < now - LOST_RUN_AFTER)
                   .group_by(M.chat_id).subquery())
        rows = (db.query(AgentWhatsAppChat, AgentWhatsAppAccount, last_in.c.last_at)
                .join(last_in, last_in.c.chat_id == AgentWhatsAppChat.id)
                .join(AgentWhatsAppAccount, AgentWhatsAppAccount.id == AgentWhatsAppChat.account_id)
                .filter(AgentWhatsAppChat.agent_contact_id.isnot(None),
                        AgentWhatsAppAccount.auto_reply_enabled.is_(True),
                        AgentWhatsAppChat.last_dispatched_at.isnot(None),
                        AgentWhatsAppChat.last_dispatched_at >= last_in.c.last_at)
                .all())
        for chat, account, last_at in rows:
            key = (str(chat.id), last_at.isoformat())
            if key in _RETRIED or not account.is_connected():
                continue
            answered = db.query(M.id).filter(M.chat_id == chat.id, M.direction == "outbound",
                                             M.created_at > last_at,
                                             or_(M.sent_by.is_(None), M.sent_by != "auto")).first()
            if answered is not None:
                continue
            contact = db.query(AgentContact).filter(AgentContact.id == chat.agent_contact_id).first()
            if contact is None or agent_pause.is_paused(contact):
                continue
            run = (db.query(AgentCall).filter(AgentCall.agent_contact_id == contact.id,
                                              AgentCall.created_at >= last_at - timedelta(seconds=5))
                   .order_by(AgentCall.created_at.desc()).first())
            if run is not None and (run.status != "calling" or (run.started_at or run.created_at) > now - LOST_RUN_AFTER):
                continue      # разбор закончился (модель сама решила не отвечать) или ещё идёт
            _RETRIED.add(key)
            if len(_RETRIED) > 5000:
                _RETRIED.clear()
            if run is not None:
                run.status = "error"
                log = dict(run.postcall_log or {})
                log["error"] = "interrupted"
                run.postcall_log = log
            prev_out = db.query(func.max(M.created_at)).filter(M.chat_id == chat.id, M.direction == "outbound",
                                                               M.created_at < last_at).scalar()
            chat.last_dispatched_at = prev_out if prev_out is not None else last_at - timedelta(hours=24)
            db.commit()
            out.append((str(account.id), str(chat.id), str(chat.agent_contact_id)))
        return out
    except Exception as e:
        db.rollback()
        logger.warning(f"[WA-IN] lost runs check failed: {e}")
        return out
    finally:
        db.close()


async def sweep_unanswered() -> int:
    """Один проход подметания. Возвращает число запущенных разборов."""
    started = 0
    for account_id, chat_id, contact_id in await asyncio.to_thread(_lost_runs, datetime.utcnow()):
        try:
            if await dispatch_chat(account_id, chat_id, contact_id):
                started += 1
                logger.warning(f"[WA-IN] sweep: разбор чата {chat_id} оборвался — запущен повторно")
        except Exception as e:
            logger.error(f"[WA-IN] sweep lost chat {chat_id} failed: {e}", exc_info=True)
    for account_id, chat_id, contact_id in await asyncio.to_thread(_unanswered_chats, datetime.utcnow()):
        try:
            if await dispatch_chat(account_id, chat_id, contact_id):
                started += 1
                logger.warning(f"[WA-IN] sweep: чат {chat_id} остался без ответа — разбор запущен повторно")
        except Exception as e:
            logger.error(f"[WA-IN] sweep chat {chat_id} failed: {e}", exc_info=True)
    return started


async def start_sweep_loop() -> None:
    """Фоновый цикл подметания (в каждом воркере; дубли отсекают аренда и claim)."""
    await asyncio.sleep(30)
    while True:
        try:
            await sweep_unanswered()
        except Exception as e:
            logger.error(f"[WA-IN] sweep tick failed: {e}", exc_info=True)
        await asyncio.sleep(SWEEP_EVERY_SECONDS)
