"""
Карточка клиента после переписки, а не во время ответа (30.11.2026).

Владелец: «клиент пишет — агент отвечает через минуту». Разбор сообщения делал за один прогон и ответ, и
бухгалтерию CRM: память клиента, этап воронки, данные карточки, склейку, оповещение владельцу. Каждый такой
инструмент — ещё один запрос к модели ДО того, как сообщение уйдёт клиенту (по 8–20 с на запрос).

Теперь в разборе сообщения (WhatsApp, Telegram, Instagram, чат на сайте) у модели только то, что нужно для
ответа: отправка, база знаний, каталог, запись, заказ, звонок по просьбе клиента, передача менеджеру, антиспам.
Карточку обновляет отдельный короткий разбор (run_one) по всей переписке:
  • сразу после записи / заказа (клиент записался — этап и память нужны сейчас);
  • иначе когда переписка затихла на CHAT_CRM_IDLE_MINUTES (10) минут — клиент договорился или ушёл.
Отметка «карточку надо обновить» — memory.crm_sync {pending_at, due, direction} на карточке клиента, атомарно в
БД; общий цикл (start_loop) идёт в одном воркере. Выключатель: CHAT_CRM_DEFERRED=0 — как раньше, всё в разборе.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import text

from backend.core.logging import get_logger

logger = get_logger(__name__)

CHAT_DIRECTIONS = {"whatsapp_inbound", "telegram_inbound", "instagram_inbound", "webchat_inbound"}

# Уходят из разбора сообщения в отложенный разбор карточки
DEFERRED_TOOLS = {
    "update_contact_memory", "update_contact_info", "move_contact_stage",
    "find_client", "merge_contacts", "send_webhook", "send_telegram_notification",
}
# Успешный вызов — карточку обновляем сразу, не дожидаясь тишины
TRIGGER_TOOLS = {"create_booking", "reschedule_booking", "cancel_booking", "create_order",
                 "update_order", "answer_waitlist_offer", "add_to_waitlist"}

TICK_SECONDS = 30
BATCH = 20
MAX_ITERATIONS = 5
HISTORY_ITEMS = 40

REPLY_NOTE = """

СЕЙЧАС ТОЛЬКО ОТВЕТЬ КЛИЕНТУ. Карточку клиента (память, этап воронки, данные, заметки) обновит отдельный
разбор после переписки — инструментов для этого здесь нет, не ищи их и не откладывай ответ ради них.
Запись, заказ, звонок по просьбе клиента, передачу менеджеру делай как обычно."""

CRM_TASK = """ПЕРЕПИСКА С КЛИЕНТОМ ЗАТИХЛА — ОБНОВИ КАРТОЧКУ КЛИЕНТА.
Клиенту ничего не пиши: ответы уже отправлены. Твоя задача — только CRM по всей переписке ниже:
1. update_contact_memory — итог разговора одной фразой и новые факты о клиенте (что хочет, имя, бюджет, ниша,
   договорённости). Ничего нового не узнали — не вызывай.
2. move_contact_stage — этап воронки по тому, к чему пришли (записался / купил / думает / отказался). Этап и так
   верный — не трогай.
3. update_contact_info — имя, компания, email, день рождения, если клиент их назвал, а в карточке их нет.
4. Остальное (find_client / merge_contacts, оповещение владельцу) — только если это действительно нужно.
Закончил — ответь одним словом «готово»."""


def enabled() -> bool:
    return os.getenv("CHAT_CRM_DEFERRED", "1").strip().lower() not in ("0", "false", "no", "off")


def idle_minutes() -> float:
    try:
        return max(1.0, float(os.getenv("CHAT_CRM_IDLE_MINUTES", "10")))
    except ValueError:
        return 10.0


def applies(call_direction: Optional[str]) -> bool:
    return enabled() and (call_direction or "").lower() in CHAT_DIRECTIONS


def _tool_name(t: Dict[str, Any]) -> str:
    return t.get("name") or (t.get("function") or {}).get("name") or ""


def reply_only(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Инструменты разбора сообщения без отложенных (CRM)."""
    return [t for t in tools if _tool_name(t) not in DEFERRED_TOOLS]


def crm_only(tools: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [t for t in tools if _tool_name(t) in DEFERRED_TOOLS]


def trigger_hit(tool_calls_log: List[Dict[str, Any]]) -> bool:
    """В разборе прошла запись / заказ — карточку обновляем сразу."""
    for t in tool_calls_log or []:
        if t.get("tool") not in TRIGGER_TOOLS:
            continue
        r = t.get("result")
        if isinstance(r, dict) and (r.get("ok") or r.get("success")) and not r.get("needs_confirmation"):
            return True
    return False


def mark_pending(db, contact_id, direction: str, due: bool = False) -> None:
    """Карточку клиента надо обновить. Атомарно: due, раз поставленный, не снимается новым сообщением."""
    if not contact_id:
        return
    try:
        db.execute(text(
            "UPDATE agent_contacts SET memory = COALESCE(memory, '{}'::jsonb) || jsonb_build_object("
            "'crm_sync', jsonb_build_object('pending_at', CAST(:now AS text), 'direction', CAST(:dir AS text), "
            "'due', (COALESCE((memory->'crm_sync'->>'due')::boolean, false) OR CAST(:due AS boolean)))) "
            "WHERE id = :cid"
        ), {"now": datetime.utcnow().isoformat(), "dir": direction or "", "due": bool(due), "cid": str(contact_id)})
        db.commit()
    except Exception as e:
        db.rollback()
        logger.warning(f"[CHAT-CRM] mark_pending {contact_id}: {e}")


def _due_contacts(db, now: datetime) -> List[Dict[str, Any]]:
    cutoff = (now - timedelta(minutes=idle_minutes())).isoformat()
    rows = db.execute(text(
        "SELECT id, memory->'crm_sync'->>'pending_at' AS p, memory->'crm_sync'->>'direction' AS d "
        "FROM agent_contacts "
        "WHERE memory ? 'crm_sync' AND memory->'crm_sync'->>'pending_at' IS NOT NULL "
        "AND ((memory->'crm_sync'->>'due') = 'true' OR memory->'crm_sync'->>'pending_at' < :cutoff) "
        "AND (ai_busy_until IS NULL OR ai_busy_until < :now) "
        "ORDER BY memory->'crm_sync'->>'pending_at' LIMIT :n"
    ), {"cutoff": cutoff, "now": now, "n": BATCH}).fetchall()
    return [{"id": str(r[0]), "pending_at": r[1], "direction": r[2] or "whatsapp_inbound"} for r in rows]


def _claim(db, contact_id: str, pending_at: str) -> bool:
    """Снять отметку, только если с момента чтения не пришло новое сообщение (и другой воркер не взял)."""
    row = db.execute(text(
        "UPDATE agent_contacts SET memory = memory - 'crm_sync' "
        "WHERE id = :cid AND memory->'crm_sync'->>'pending_at' = :p RETURNING id"
    ), {"cid": contact_id, "p": pending_at}).fetchone()
    db.commit()
    return row is not None


def _history_text(db, contact) -> str:
    from backend.services import inbox_service
    try:
        items = inbox_service.timeline(db, contact, limit=HISTORY_ITEMS).get("items") or []
    except Exception as e:
        logger.warning(f"[CHAT-CRM] timeline {contact.id}: {e}")
        items = []
    lines = []
    for it in items[-HISTORY_ITEMS:]:
        ts = (it.get("ts") or "")[:16].replace("T", " ")
        if it.get("type") == "call":
            lines.append(f"[{ts}] звонок ({it.get('outcome') or it.get('status') or ''}): "
                         f"{(it.get('transcript') or '')[:800]}")
            continue
        who = "клиент" if it.get("direction") == "inbound" else ("владелец" if it.get("who") == "owner" else "агент")
        body = (it.get("text") or "").strip() or ("(файл)" if it.get("attachment") else "")
        lines.append(f"[{ts}] {who} ({it.get('channel')}): {body[:600]}")
    return "\n".join(lines) or "(сообщений нет)"


def _card_text(contact) -> str:
    mem = contact.memory if isinstance(contact.memory, dict) else {}
    keep = {k: v for k, v in mem.items() if k in ("summary", "call_summary", "key_facts", "niche", "need",
                                                  "direction_need", "budget", "notes")}
    return (f"agent_contact_id: {contact.id}\nИмя: {contact.name or '—'}\nТелефон: {contact.phone or '—'}\n"
            f"Этап сейчас: {contact.status or '—'}\nПамять: {json.dumps(keep, ensure_ascii=False)[:2000]}")


async def run_one(contact_id: str, direction: str) -> bool:
    """Один отложенный разбор карточки клиента. True — прошёл (или делать нечего)."""
    from backend.db.session import SessionLocal
    from backend.models.agent_config import AgentConfig
    from backend.models.agent_contact import AgentContact
    from backend.models.user import User
    from backend.services import agent_tools, contact_lease
    from backend.services.agent_prompts import build_orchestrator_prompt
    from backend.services.credit_service import CreditService, usage_cost_usd
    from backend.services.openrouter_client import get_openrouter_client

    db = SessionLocal()
    try:
        contact = db.query(AgentContact).filter(AgentContact.id == contact_id).first()
        if contact is None:
            return True
        if getattr(contact, "ai_pause_reason", None) == "spam":
            return True
        agent_config = db.query(AgentConfig).filter(AgentConfig.id == contact.agent_config_id).first()
        user = db.query(User).filter(User.id == contact.user_id).first()
        if agent_config is None or user is None or not user.has_agent_chat_access():
            return True
        try:
            CreditService.precheck(db, user)
        except Exception:
            return True
        if not await contact_lease.acquire(db, contact.id, wait_seconds=0):
            return False      # клиент снова пишет — карточку обновим после
        prompt_tokens = completion_tokens = 0
        cost_usd = 0.0
        tool_log: List[str] = []
        try:
            tools = crm_only(await agent_tools.build_postcall_tools(agent_config, db))
            if not tools:
                return True
            context = {
                "agent_config_id": str(agent_config.id), "user_id": str(user.id), "user": user,
                "agent_config": agent_config, "surface": "postcall",
                "current_contact_id": str(contact.id), "call_direction": direction,
            }
            messages: List[Dict[str, Any]] = [
                {"role": "system", "content": build_orchestrator_prompt(agent_config, include_time_block=False, db=db)},
                {"role": "user", "content": f"{CRM_TASK}\n\nКАРТОЧКА КЛИЕНТА:\n{_card_text(contact)}\n\n"
                                            f"ПЕРЕПИСКА (старые → новые):\n{_history_text(db, contact)}"},
            ]
            client = get_openrouter_client()
            for _ in range(MAX_ITERATIONS):
                resp = await client.chat_completion(model=agent_config.orchestrator_model, messages=messages,
                                                    tools=tools, temperature=0.3)
                usage = resp.get("usage") or {}
                prompt_tokens += int(usage.get("prompt_tokens") or 0)
                completion_tokens += int(usage.get("completion_tokens") or 0)
                cost_usd += usage_cost_usd(usage)
                msg = resp["choices"][0]["message"]
                calls = msg.get("tool_calls") or []
                if not calls:
                    break
                messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
                for tc in calls:
                    fn = tc.get("function") or {}
                    name = fn.get("name", "")
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    if name not in DEFERRED_TOOLS:
                        result = json.dumps({"ok": False, "error": "Здесь только обновление карточки клиента."},
                                            ensure_ascii=False)
                    else:
                        result = await agent_tools.execute_tool(name, args, context, db)
                    tool_log.append(name)
                    messages.append({"role": "tool", "tool_call_id": tc.get("id"), "content": result})
            logger.info(f"[CHAT-CRM] contact {contact.id}: карточка обновлена после переписки ({tool_log or 'без изменений'})")
            return True
        finally:
            contact_lease.release(db, contact.id)
            if prompt_tokens or completion_tokens:
                try:
                    CreditService.charge(db=db, user_id=user.id, model_slug=agent_config.orchestrator_model,
                                         prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                                         ref_type="postcall", ref_id=None, notes="chat_crm",
                                         cost_usd=cost_usd)
                except Exception as ce:
                    logger.error(f"[CHAT-CRM] charge failed: {ce}")
    except Exception as e:
        logger.error(f"[CHAT-CRM] contact {contact_id}: {e}", exc_info=True)
        try:
            db.rollback()
        except Exception:
            pass
        return False
    finally:
        db.close()


async def tick() -> int:
    from backend.db.session import SessionLocal

    def _pick() -> List[Dict[str, Any]]:
        db = SessionLocal()
        try:
            picked = []
            for row in _due_contacts(db, datetime.utcnow()):
                if _claim(db, row["id"], row["pending_at"]):
                    picked.append({"id": row["id"], "direction": row["direction"]})
            return picked
        finally:
            db.close()

    done = 0
    for item in await asyncio.to_thread(_pick):
        ok = await run_one(item["id"], item["direction"])
        if not ok:
            def _back(cid=item["id"], d=item["direction"]):
                db = SessionLocal()
                try:
                    mark_pending(db, cid, d)
                finally:
                    db.close()
            await asyncio.to_thread(_back)
        done += 1
    return done


async def start_loop() -> None:
    logger.info(f"[CHAT-CRM] loop started (tick {TICK_SECONDS}s, idle {idle_minutes():.0f} min)")
    while True:
        try:
            if enabled():
                await tick()
        except Exception as e:
            logger.error(f"[CHAT-CRM] tick failed: {e}", exc_info=True)
        await asyncio.sleep(TICK_SECONDS)
