"""
Клиент замолчал в переписке → звонок в WhatsApp → не взял → владельцу (30.11.2026, салон Тай Сабай:
«не хочу, чтобы агент терял или сливал клиентов»).

Настройка агента `agent_configs.silence_call_minutes` (0 / NULL — выключено; 30–240). Если клиент
писал боту (за последние сутки), бот ответил последним, а клиент молчит дольше настройки, — агент сам
звонит ему: сначала звонок в WhatsApp, не взял — на номер О! (порядок каналов `wa_first`, переход по
`call_retry._switch_channel`). Ответил — голосовой агент ведёт к записи (функции записи на звонке).
Не взял ни по одному каналу — владельцу Telegram-бот агента + push в приложение: кто, о чём шла речь,
что звонили. Позвонить нельзя (тариф без звонков, нет WhatsApp-звонков и номера О!, «не звонить»,
лимит звонков) — сразу сообщение владельцу, чтобы клиент не потерялся.

Один звонок на одно молчание: якорь — время последнего сообщения бота (`memory.silence_call.anchor`,
атомарно между воркерами). Не трогаем: паузу (владелец ведёт сам), последнее сообщение владельца,
закрытые этапы, клиента с уже стоящим звонком или будущей записью, сделанной после его сообщения.
Звоним только в окне звонков агента; замолчал вечером — звонок утром, но не позже MAX_AGE.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import text as _sql

from backend.core.logging import get_logger

logger = get_logger(__name__)

MARK = "[клиент замолчал в переписке]"
OPTIONS = (0, 30, 60, 120, 180, 240)
CLIENT_WINDOW = timedelta(hours=24)      # клиент писал не раньше — старые диалоги не обзваниваем
MAX_AGE = timedelta(hours=18)            # бот ответил давно (позже — это уже не «замолчал», а ушёл)
PER_AGENT_TICK = 10


def minutes_of(agent) -> int:
    try:
        v = int(getattr(agent, "silence_call_minutes", None) or 0)
    except (TypeError, ValueError):
        return 0
    return v if v > 0 else 0


def clean_minutes(value) -> int:
    try:
        v = int(value or 0)
    except (TypeError, ValueError):
        raise ValueError("Время ожидания — число минут")
    if v <= 0:
        return 0
    return max(15, min(v, 24 * 60))


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _naive(dt) -> Optional[datetime]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


def _models():
    from backend.models.agent_instagram import AgentInstagramMessage
    from backend.models.agent_telegram_account import AgentTelegramMessage
    from backend.models.agent_whatsapp import AgentWhatsAppMessage
    from backend.models.webchat import AgentWebChatMessage
    return (("whatsapp", AgentWhatsAppMessage), ("telegram", AgentTelegramMessage),
            ("instagram", AgentInstagramMessage), ("webchat", AgentWebChatMessage))


def last_messages(db, contact_id) -> dict:
    """{'last': {at, direction, sent_by, channel, text}, 'last_in': datetime | None} по всем каналам."""
    from sqlalchemy import func
    last, last_in = None, None
    for channel, model in _models():
        try:
            row = (db.query(model.created_at, model.direction, model.sent_by, model.body)
                   .filter(model.agent_contact_id == contact_id)
                   .order_by(model.created_at.desc()).first())
            v_in = db.query(func.max(model.created_at)).filter(
                model.agent_contact_id == contact_id, model.direction == "inbound").scalar()
        except Exception:
            db.rollback()
            continue
        v_in = _naive(v_in)
        if v_in is not None and (last_in is None or v_in > last_in):
            last_in = v_in
        if row is None or row[0] is None:
            continue
        at = _naive(row[0])
        if last is None or at > last["at"]:
            last = {"at": at, "direction": row[1] or "inbound", "sent_by": row[2], "channel": channel,
                    "text": row[3] or ""}
    return {"last": last, "last_in": last_in}


def _anchor(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def _state(contact) -> dict:
    mem = contact.memory if isinstance(contact.memory, dict) else {}
    st = mem.get("silence_call")
    return st if isinstance(st, dict) else {}


def _called_recently(contact, now: datetime) -> bool:
    """Звонок «клиент замолчал» этому клиенту уже был за последние call_policy.SILENCE_REPEAT_DAYS
    (владелец 03.12.2026: «один звонок, всего лишь один, после этого агент не звонит»)."""
    from backend.services.call_policy import SILENCE_REPEAT_DAYS
    st = _state(contact)
    if st.get("outcome") != "call" or not st.get("at"):
        return False
    try:
        at = datetime.fromisoformat(str(st["at"]))
    except ValueError:
        return False
    return now - at < timedelta(days=SILENCE_REPEAT_DAYS)


def _thread_rows(db, contact_id, per_channel: int = 8) -> list:
    """Последние сообщения клиента во всех каналах одной лентой (старые → новые)."""
    from types import SimpleNamespace
    rows = []
    for channel, model in _models():
        try:
            got = (db.query(model.created_at, model.direction, model.sent_by, model.body)
                   .filter(model.agent_contact_id == contact_id)
                   .order_by(model.created_at.desc()).limit(per_channel).all())
        except Exception:
            db.rollback()
            continue
        rows.extend(SimpleNamespace(created_at=_naive(r[0]), direction=r[1] or "inbound", sent_by=r[2],
                                    body=r[3] or "", channel=channel) for r in got if r[0] is not None)
    rows.sort(key=lambda m: m.created_at)
    return rows


def _ordered_since(db, contact_id, last_in) -> bool:
    """Клиент оформил заказ (не отменённый) после своего последнего сообщения или за час до него. Бот после
    заказа пишет последним («заказ принят», QR) — без этой проверки молчание после заказа выглядело как
    «клиент пропал», и через N минут агент звонил тому, кто уже всё заказал (04.12.2026)."""
    if last_in is None:
        return False
    try:
        from backend.models.order import Order
        row = db.query(Order.id).filter(
            Order.contact_id == contact_id, Order.status != "cancelled",
            Order.created_at >= last_in - timedelta(hours=1)).first()
        return row is not None
    except Exception:
        db.rollback()
        return False


def _client_waits(db, contact_id) -> bool:
    """Последнее слово клиента: «я сам позвоню», «попозже», «подумаю», «я на работе» или он сам назвал время
    звонка (такой звонок ставит агент) — автоматический звонок «замолчал» не нужен (владелец 03.12.2026:
    «клиент сказал „давайте я попозже“, „я сам позвоню“ — всё, ждём»)."""
    from backend.services import chat_conscience
    try:
        req = chat_conscience.call_request(_thread_rows(db, contact_id), max_age_hours=48)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[SILENCE-CALL] client words check {contact_id}: {e}")
        return False
    return chat_conscience.client_waits(req)


def _called_after(db, agent, contact, since: datetime) -> bool:
    """После последнего сообщения клиента уже был звонок: наш (по его просьбе, взял или нет) или его входящий."""
    since_aware = since.replace(tzinfo=timezone.utc)
    try:
        from backend.services.call_retry import _last_outbound
        call, _ = _last_outbound(db, contact.id)
        if call is not None and call.created_at is not None and _naive(call.created_at) >= since:
            return True
    except Exception:
        db.rollback()
    try:
        from backend.services.agent_contact_phones import voice_call_since
        return bool(voice_call_since(db, contact, agent.user_id, since_aware))
    except Exception:
        db.rollback()
        return False


def _in_window(agent, now_utc: datetime) -> bool:
    from backend.core.timezone_utils import BISHKEK
    from backend.services.agent_tools import call_window
    window = call_window(agent)
    if window is None:
        return True
    h = now_utc.replace(tzinfo=timezone.utc).astimezone(BISHKEK).hour
    return window[0] <= h < window[1]


def due(db, agent, contact, now: Optional[datetime] = None) -> Optional[dict]:
    """Пора звонить молчащему клиенту? {anchor, channel, text, silent_min} или None."""
    now = now or _now()
    wait = minutes_of(agent)
    if not wait:
        return None
    from backend.services import agent_pause, call_policy, call_stop
    if agent_pause.is_paused(contact):
        return None
    if call_stop.stage_label_if_closed(contact, agent):
        return None
    if call_policy.asked_no_calls(contact):
        return None              # клиент просил не звонить / не писать (03.12.2026)
    if _called_recently(contact, now):
        return None              # один звонок «клиент замолчал» в неделю — дальше только переписка
    if call_policy.has_booking_soon(db, contact, days_back=0):
        return None              # клиент уже записан — записанным не звоним (03.12.2026)
    msgs = last_messages(db, contact.id)
    last, last_in = msgs["last"], msgs["last_in"]
    if last is None or last["direction"] != "outbound" or last_in is None:
        return None              # клиент написал последним — ему ответит обычный разбор
    if (last.get("sent_by") or "") in ("owner", "auto"):
        return None              # владелец ведёт диалог сам / служебный ответ платформы
    if now - last_in > CLIENT_WINDOW:
        return None
    silent = now - last["at"]
    if silent < timedelta(minutes=wait) or silent > MAX_AGE:
        return None
    anchor = _anchor(last["at"])
    if _state(contact).get("anchor") == anchor:
        return None              # по этому молчанию уже звонили (или сообщили владельцу)
    from backend.services.call_retry import _has_scheduled_call
    if _has_scheduled_call(db, contact.id):
        return None              # звонок уже стоит (модель договорилась о времени)
    if _called_after(db, agent, contact, last_in):
        return None              # после его сообщения уже был звонок (по его просьбе / он сам звонил) — ждём
    if _client_waits(db, contact.id):
        return None              # «я сам позвоню / попозже / подумаю» или сам назвал время — ждём (03.12.2026)
    try:
        from backend.models.booking import Booking, ACTIVE_STATUSES
        booked = db.query(Booking.id).filter(
            Booking.contact_id == contact.id, Booking.status.in_(list(ACTIVE_STATUSES)),
            Booking.created_at >= last_in - timedelta(hours=1)).first()
        if booked is not None:
            return None          # клиент записался — цель достигнута
    except Exception:
        db.rollback()
    if _ordered_since(db, contact.id, last_in):
        return None              # клиент оформил заказ — цель достигнута (04.12.2026, суши-доставка)
    return {"anchor": anchor, "prev": _state(contact).get("anchor") or "", "channel": last["channel"],
            "text": last["text"], "silent_min": int(silent.total_seconds() // 60)}


def claim(db, contact, anchor: str, outcome: str, prev: str) -> bool:
    """Атомарно занять молчание (между воркерами gunicorn): якорь меняется, только если в базе всё ещё prev —
    то, что видел этот воркер, когда решал звонить."""
    try:
        row = db.execute(_sql(
            "UPDATE agent_contacts SET memory = COALESCE(memory, CAST('{}' AS jsonb)) || jsonb_build_object("
            "'silence_call', jsonb_build_object('anchor', CAST(:anchor AS text), 'outcome', CAST(:outcome AS text), "
            "'at', CAST(:ts AS text))) "
            "WHERE id = :cid AND COALESCE(memory->'silence_call'->>'anchor', '') = :prev RETURNING id"
        ), {"cid": str(contact.id), "anchor": anchor, "outcome": outcome, "ts": _anchor(_now()), "prev": prev}).first()
        db.commit()
        return row is not None
    except Exception as e:
        db.rollback()
        logger.warning(f"[SILENCE-CALL] claim {contact.id}: {e}")
        return False


CHANNEL_NAMES = {"whatsapp": "WhatsApp", "telegram": "Telegram", "instagram": "Instagram", "webchat": "чате на сайте"}


def _who(contact) -> str:
    name = (contact.name or "").strip()
    phone = (getattr(contact, "phone", "") or "").strip()
    if phone.startswith("web:"):
        phone = ""
    return " · ".join(x for x in (name, phone) if x) or "клиент"


def _clip(s: str, n: int = 160) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


async def notify_owner(db, agent, contact, text_: str) -> None:
    """Владельцу: Telegram-бот агента + push в приложение. Сбой одного канала не мешает другому."""
    from backend.services.owner_notifications import _send
    try:
        await _send(agent, db, text_)
    except Exception as e:
        logger.warning(f"[SILENCE-CALL] telegram to owner failed: {e}")
    try:
        from backend.services import push_service
        await push_service.send_to_user(agent.user_id, "Клиент не на связи", _clip(text_, 180),
                                        url=f"/static/inbox.html?contact={contact.id}", tag=f"silence-{contact.id}")
    except Exception as e:
        logger.warning(f"[SILENCE-CALL] push to owner failed: {e}")


async def handle(db, agent, user, contact, info: dict) -> str:
    """Позвонить молчащему клиенту или сразу сообщить владельцу. Возвращает итог: call | owner."""
    from backend.services.agent_tools import agent_can_call_contact, fn_create_agent_task
    channel = CHANNEL_NAMES.get(info["channel"], info["channel"])
    can, why = agent_can_call_contact(db, user, contact, initiative=False)
    error = why if not can else None
    if can:
        notes = (f"{MARK} Клиент писал в {channel} и замолчал на {info['silent_min']} мин после нашего ответа: "
                 f"«{_clip(info['text'], 300)}». Позвони один раз: коротко скажи, что видишь его вопрос в переписке, "
                 "ответь на вопросы и предложи записать прямо на звонке. Отказался или хочет продолжить в переписке — "
                 "хорошо, вежливо попрощайся, больше не звони и не обещай перезвонить.")
        res = await fn_create_agent_task(
            {"agent_contact_id": str(contact.id), "delay_minutes": 1, "channel_order": "whatsapp_first",
             "title": "Звонок: клиент замолчал в переписке", "notes": notes},
            str(user.id), str(agent.id), db, channel="call")
        if res.get("ok"):
            logger.info(f"[SILENCE-CALL] contact {contact.id}: молчит {info['silent_min']} мин — звонок "
                        f"(задача {res.get('task_id')})")
            return "call"
        error = res.get("hint") or res.get("message") or res.get("error") or "звонок не поставился"
    await notify_owner(db, agent, contact, (
        f"⏳ Клиент не отвечает {info['silent_min']} мин: {_who(contact)} ({channel}).\n"
        f"Последнее сообщение бота: «{_clip(info['text'])}»\n"
        f"Позвонить сам агент не смог: {error}. Свяжитесь с клиентом, чтобы не потерять запись."))
    logger.info(f"[SILENCE-CALL] contact {contact.id}: позвонить нельзя ({error}) — сообщили владельцу")
    return "owner"


async def run(db) -> int:
    """Проход по агентам с включённой настройкой (тик weekly_jobs, раз в 5 мин)."""
    from backend.models.agent_config import AgentConfig
    from backend.models.agent_contact import AgentContact
    from backend.models.user import User
    now = _now()
    done = 0
    try:
        agents = db.query(AgentConfig).filter(AgentConfig.is_active == True,  # noqa: E712
                                              AgentConfig.silence_call_minutes > 0).all()
    except Exception as e:
        db.rollback()
        logger.warning(f"[SILENCE-CALL] agents query failed: {e}")
        return 0
    for agent in agents:
        if not _in_window(agent, now):
            continue
        try:
            user = db.query(User).filter(User.id == agent.user_id).first()
            if user is None:
                continue
            contacts = db.query(AgentContact).filter(
                AgentContact.agent_config_id == agent.id,
                AgentContact.updated_at >= now - CLIENT_WINDOW - timedelta(hours=1),
            ).order_by(AgentContact.updated_at.desc()).limit(200).all()
            n = 0
            for contact in contacts:
                if n >= PER_AGENT_TICK:
                    break
                info = due(db, agent, contact, now)
                if info is None or not claim(db, contact, info["anchor"], "pending", info["prev"]):
                    continue
                db.refresh(contact)
                outcome = await handle(db, agent, user, contact, info)
                claim(db, contact, info["anchor"], outcome, info["anchor"])
                n += 1
            done += n
        except Exception as e:
            logger.warning(f"[SILENCE-CALL] agent {agent.id}: {e}", exc_info=True)
            db.rollback()
    return done


def is_silence_task(task) -> bool:
    return task is not None and MARK in (getattr(task, "description", "") or "")


async def after_missed(db, agent, contact, task) -> None:
    """Звонок «клиент замолчал» (или звонок, о котором клиент попросил сам) не взяли — без автоповторов:
    этап «Не ответили» (если он есть в воронке владельца) и сообщение владельцу. Напишет сам — снова «В работе»."""
    from backend.services import call_policy, sales_funnel
    asked = call_policy.is_client_asked_task(task)
    last = last_messages(db, contact.id)["last"] or {}
    channel = CHANNEL_NAMES.get(last.get("channel"), "переписке")
    stage = None
    try:
        stage = sales_funnel.move_no_answer(agent, contact)
    except Exception as e:  # noqa: BLE001 — этап не главное, владельца всё равно предупредим
        logger.warning(f"[SILENCE-CALL] stage no_answer {contact.id}: {e}")
    if stage:
        contact.next_step_text = "Не ответил ни в переписке, ни на звонок — ждём, когда напишет сам"
    else:
        contact.next_step_text = "Не ответил ни в переписке, ни на звонок — свяжитесь сами"
    contact.next_step_at = None
    db.commit()
    label = ""
    if stage:
        from backend.core.pipeline_stages import get_agent_stages
        label = next((s.get("label") for s in get_agent_stages(agent) if s.get("key") == stage), stage)
    what = ("Просил позвонить — агент позвонил в назначенное время, не взял трубку." if asked
            else f"Перестал отвечать в {channel}, агент позвонил — не взял трубку.")
    await notify_owner(db, agent, contact, (
        f"📵 Клиент не вышел на связь: {_who(contact)}.\n"
        f"{what}\n"
        f"Последнее сообщение бота: «{_clip(last.get('text'))}»\n"
        + (f"Карточка в «{label}», агент больше не звонит и не пишет. Напишет сам — вернётся «В работе»."
           if stage else "Агент больше не звонит. Если клиент важен — свяжитесь с ним сами.")))
