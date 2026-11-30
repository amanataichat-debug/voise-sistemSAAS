"""
Звонков нет клиентам в закрытых этапах воронки (30.11.2026).

Владелец: «агент звонит даже тем, кто в «Успехе» — клиент согласился, его уже ведёт
админ, а агент снова предлагает подключение». В коде не было запрета: ни у инструментов
звонка, ни в планировщике. Звонок, поставленный ДО того, как клиента перевели в «Успех»
(или «Отказ», «Не звонить»), всё равно набирался.

Правило: этап с kind "won" или "lost" (у стадий по умолчанию — success, rejected,
do_not_call; у своих воронок — как отметил владелец) закрывает инициативу агента:
  * инструменты звонка в разборе звонка/переписки (surface "postcall") и в приёме
    заявок с сайта (surface "public") отказывают с объяснением;
  * планировщик отменяет уже поставленный агентом звонок такому клиенту;
  * звонок по прямой команде владельца (чат с агентом, голосовой помощник, кнопка
    «Позвонить» в инбоксе) не запрещается — владелец знает, зачем звонит.
"""
from typing import Optional

from backend.core.logging import get_logger

logger = get_logger(__name__)

CALL_TOOLS = ("create_agent_task", "trigger_immediate_call", "bulk_schedule_calls")
OWNER_CREATED = ("owner", "owner_chat")
AGENT_SURFACES = ("postcall", "public")


def closed_stages(agent_config) -> dict:
    """{ключ этапа: название} для этапов won/lost этого агента."""
    from backend.core.pipeline_stages import get_agent_stages, AGENT_CONTACT_STAGES
    out = {s["key"]: s.get("label") or s["key"]
           for s in get_agent_stages(agent_config) if s.get("kind") in ("won", "lost")}
    # Системные ключи закрыты всегда, даже если в своей воронке их нет
    for s in AGENT_CONTACT_STAGES:
        if s.get("kind") in ("won", "lost"):
            out.setdefault(s["key"], s["label"])
    return out


def stage_label_if_closed(contact, agent_config) -> Optional[str]:
    if contact is None:
        return None
    status = (getattr(contact, "status", None) or "").strip()
    return closed_stages(agent_config).get(status) if status else None


def refusal_text(label: str) -> str:
    return (f"Клиент в этапе «{label}» — агент ему не звонит. Если клиент сам написал, "
            "ответь в переписке. Позвонить можно только по прямой просьбе владельца "
            "или если клиента вернули в открытый этап.")


def tool_refusal(tool_name: str, tool_args: dict, context: dict, db) -> Optional[str]:
    """Отказ инструменту звонка, если он вызван не владельцем и клиент в закрытом этапе."""
    if tool_name not in CALL_TOOLS or context.get("surface") not in AGENT_SURFACES:
        return None
    try:
        from backend.models.agent_contact import AgentContact
        agent_config = context.get("agent_config")
        if agent_config is None:
            from backend.models.agent_config import AgentConfig
            agent_config = db.query(AgentConfig).filter(
                AgentConfig.id == context.get("agent_config_id")).first()
        args = tool_args or {}
        if tool_name == "bulk_schedule_calls":
            stage = (args.get("stage") or "").strip()
            closed = closed_stages(agent_config)
            if stage in closed:
                return refusal_text(closed[stage])
            return None  # список id фильтрует сам fn_bulk_schedule_calls
        cid = args.get("agent_contact_id") or context.get("current_contact_id")
        if not cid:
            return None
        contact = db.query(AgentContact).filter(
            AgentContact.id == cid, AgentContact.user_id == context.get("user_id")).first()
        label = stage_label_if_closed(contact, agent_config)
        return refusal_text(label) if label else None
    except Exception as e:  # noqa: BLE001 — проверка не должна ронять разбор
        logger.warning(f"[CALL-STOP] check failed for {tool_name}: {e}")
        return None


def mark_owner_task(db, result: dict) -> None:
    """Задача на звонок, поставленная командой владельца в чате, — created_by="owner_chat"."""
    tid = (result or {}).get("task_id")
    if not tid:
        return
    try:
        from backend.models.task import Task
        task = db.query(Task).filter(Task.id == tid).first()
        if task is not None and not getattr(task, "created_by", None):
            task.created_by = "owner_chat"
            db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[CALL-STOP] mark owner task {tid}: {e}")
        try:
            db.rollback()
        except Exception:
            pass
