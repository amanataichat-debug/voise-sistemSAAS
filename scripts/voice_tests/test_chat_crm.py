"""Переписка: сначала ответ клиенту, карточку обновляет отложенный разбор (services/chat_crm.py, 30.11.2026).

Часть 1 — без базы: какие инструменты уходят из разбора сообщения, что считается «записался».
Часть 2 — PostgreSQL при CHAT_CRM_TEST_DATABASE_URL: отметка, тишина, «сразу после записи», занятый клиент,
двойной забор, отложенный разбор с фальшивой моделью и разбор сообщения без CRM-инструментов.
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("CHAT_CRM_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "sqlite://", PRODUCTION="true",
                  OPENAI_API_KEY="k", JWT_SECRET_KEY="chat-crm-test-secret-0123456789abcdef")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from backend.services import chat_crm  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# ── часть 1 ──
def tool(name):
    return {"type": "function", "function": {"name": name, "parameters": {}}}


names = ["whatsapp_send_message", "update_contact_memory", "move_contact_stage", "create_booking",
         "search_knowledge_base", "update_contact_info", "notify_owner_handoff", "create_agent_task",
         "merge_contacts", "find_client", "block_spam_contact"]
left = [t["function"]["name"] for t in chat_crm.reply_only([tool(n) for n in names])]
check("в разборе сообщения нет памяти, этапа, данных карточки, склейки",
      not ({"update_contact_memory", "move_contact_stage", "update_contact_info", "merge_contacts", "find_client"} & set(left)))
check("ответ, запись, звонок, менеджер, антиспам остались",
      {"whatsapp_send_message", "create_booking", "create_agent_task", "notify_owner_handoff", "block_spam_contact",
       "search_knowledge_base"} <= set(left))
check("отложенный разбор получает только CRM",
      {t["function"]["name"] for t in chat_crm.crm_only([tool(n) for n in names])} <= chat_crm.DEFERRED_TOOLS)
check("переписка — да, звонок — нет", chat_crm.applies("whatsapp_inbound") and chat_crm.applies("telegram_inbound")
      and chat_crm.applies("instagram_inbound") and chat_crm.applies("webchat_inbound")
      and not chat_crm.applies("outbound") and not chat_crm.applies("inbound") and not chat_crm.applies("followup_outbound"))
os.environ["CHAT_CRM_DEFERRED"] = "0"
check("выключатель CHAT_CRM_DEFERRED=0", not chat_crm.applies("whatsapp_inbound"))
os.environ.pop("CHAT_CRM_DEFERRED")
check("записался — сразу", chat_crm.trigger_hit([{"tool": "create_booking", "result": {"ok": True, "booking": {}}}]))
check("пробный итог «записываю?» — не запись", not chat_crm.trigger_hit(
    [{"tool": "create_booking", "result": {"ok": True, "needs_confirmation": True, "confirmation_id": "x"}}]))
check("отказ записи — не запись", not chat_crm.trigger_hit([{"tool": "create_booking", "result": {"ok": False}}]))
check("заказ — сразу", chat_crm.trigger_hit([{"tool": "create_order", "result": {"ok": True}}]))
check("обычный ответ — ждём тишины", not chat_crm.trigger_hit([{"tool": "whatsapp_send_message", "result": {"ok": True}}]))

if not PG:
    print("SKIP часть 2: CHAT_CRM_TEST_DATABASE_URL не задан")
    print(f"ПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

# ── часть 2 ──
from sqlalchemy import text  # noqa: E402
from backend.db.session import engine, SessionLocal  # noqa: E402
from backend.models.base import Base  # noqa: E402
import backend.models  # noqa: E402,F401
from backend.models.user import User  # noqa: E402
from backend.models.subscription import SubscriptionPlan  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.agent_contact import AgentContact  # noqa: E402
from backend.models.agent_call import AgentCall  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
import app as app_module  # noqa: E402
app_module.ensure_branding_columns()
app_module.ensure_chat_v2_columns()
app_module.ensure_booking_tables()

db = SessionLocal()
plan = SubscriptionPlan(code="profi", name="Profi", price=5990, max_assistants=3, description="p", is_active=True)
db.add(plan)
db.flush()
u = User(email="crm@kg.kg", password_hash="x", email_verified=True, first_name="Тест",
         subscription_plan_id=plan.id, subscription_end_date=datetime.now(timezone.utc) + timedelta(days=20))
db.add(u)
db.flush()
agent = AgentConfig(user_id=u.id, name="Бот", uses_hardcoded_prompt=True)
db.add(agent)
db.flush()
c1 = AgentContact(agent_config_id=agent.id, user_id=u.id, phone="+996700000001", name="Айгерим", status="new",
                  memory={"key_facts": ["старый факт"]})
c2 = AgentContact(agent_config_id=agent.id, user_id=u.id, phone="+996700000002", name="Бек", status="new", memory={})
db.add_all([c1, c2])
db.commit()
c1_id, c2_id = str(c1.id), str(c2.id)


def mem(cid):
    s = SessionLocal()
    try:
        return s.query(AgentContact).filter(AgentContact.id == cid).first().memory or {}
    finally:
        s.close()


def shift(cid, minutes):
    s = SessionLocal()
    try:
        s.execute(text("UPDATE agent_contacts SET memory = jsonb_set(memory, '{crm_sync,pending_at}', "
                       "to_jsonb(CAST(:p AS text))) WHERE id = :c"),
                  {"p": (datetime.utcnow() - timedelta(minutes=minutes)).isoformat(), "c": cid})
        s.commit()
    finally:
        s.close()


chat_crm.mark_pending(db, c1_id, "whatsapp_inbound")
m = mem(c1_id)
check("отметка ставится, старая память цела", m.get("crm_sync", {}).get("pending_at") and m.get("key_facts") == ["старый факт"])
check("сразу после ответа — не берём (ждём тишины)", not chat_crm._due_contacts(db, datetime.utcnow()))
shift(c1_id, 11)
due = chat_crm._due_contacts(db, datetime.utcnow())
check("10 минут тишины — берём", [d["id"] for d in due] == [c1_id] and due[0]["direction"] == "whatsapp_inbound")
chat_crm.mark_pending(db, c2_id, "telegram_inbound", due=True)
chat_crm.mark_pending(db, c2_id, "telegram_inbound", due=False)
check("после записи — сразу, новое сообщение «сразу» не снимает",
      c2_id in [d["id"] for d in chat_crm._due_contacts(db, datetime.utcnow())])
db.execute(text("UPDATE agent_contacts SET ai_busy_until = :t WHERE id = :c"),
           {"t": datetime.utcnow() + timedelta(seconds=60), "c": c2_id})
db.commit()
check("клиент сейчас в разборе — не трогаем", c2_id not in [d["id"] for d in chat_crm._due_contacts(db, datetime.utcnow())])
db.execute(text("UPDATE agent_contacts SET ai_busy_until = NULL WHERE id = :c"), {"c": c2_id})
db.commit()

row = [d for d in chat_crm._due_contacts(db, datetime.utcnow()) if d["id"] == c1_id][0]
chat_crm.mark_pending(db, c1_id, "whatsapp_inbound")       # клиент написал ещё раз между чтением и забором
check("пришло новое сообщение — старый забор не проходит", not chat_crm._claim(db, c1_id, row["pending_at"]))
shift(c1_id, 11)
row = [d for d in chat_crm._due_contacts(db, datetime.utcnow()) if d["id"] == c1_id][0]
check("забор проходит один раз", chat_crm._claim(db, c1_id, row["pending_at"])
      and not chat_crm._claim(db, c1_id, row["pending_at"]))
check("после забора отметки нет", "crm_sync" not in mem(c1_id))

# ── отложенный разбор с фальшивой моделью ──
from backend.services import openrouter_client, credit_service, agent_tools  # noqa: E402

seen = {"tools": None, "calls": []}


class FakeLLM:
    def __init__(self):
        self.n = 0

    async def chat_completion(self, model, messages, tools=None, temperature=None, **kw):
        self.n += 1
        if self.n == 1:
            seen["tools"] = [t["function"]["name"] for t in tools or []]
            seen["prompt"] = messages[-1]["content"]
            return {"usage": {"prompt_tokens": 10, "completion_tokens": 5}, "choices": [{"message": {
                "content": "", "tool_calls": [
                    {"id": "1", "function": {"name": "update_contact_memory", "arguments": json.dumps(
                        {"agent_contact_id": c1_id, "summary": "Записалась на маникюр", "key_facts": ["маникюр"]})}},
                    {"id": "2", "function": {"name": "whatsapp_send_message",
                                             "arguments": json.dumps({"agent_contact_id": c1_id, "text": "Привет"})}},
                ]}}]}
        return {"usage": {}, "choices": [{"message": {"content": "готово"}}]}


real_exec = agent_tools.execute_tool


async def spy_exec(name, args, context, db_):
    seen["calls"].append(name)
    return await real_exec(name, args, context, db_)


orig = (openrouter_client.get_openrouter_client, credit_service.CreditService.precheck,
        credit_service.CreditService.charge, agent_tools.execute_tool)
fake = FakeLLM()
openrouter_client.get_openrouter_client = lambda: fake
credit_service.CreditService.precheck = classmethod(lambda cls, d, uu: None)
charged = []
credit_service.CreditService.charge = classmethod(lambda cls, **kw: charged.append(kw))
agent_tools.execute_tool = spy_exec
try:
    ok = asyncio.run(chat_crm.run_one(c1_id, "whatsapp_inbound"))
finally:
    pass
check("отложенный разбор прошёл", ok is True)
check("модель видит только CRM-инструменты", seen["tools"] and set(seen["tools"]) <= chat_crm.DEFERRED_TOOLS
      and "update_contact_memory" in seen["tools"], str(seen["tools"]))
check("в задании карточка и переписка", "КАРТОЧКА КЛИЕНТА" in (seen.get("prompt") or "") and "ПЕРЕПИСКА" in seen["prompt"])
check("отправка клиенту из отложенного разбора не выполняется", "whatsapp_send_message" not in seen["calls"])
facts = mem(c1_id).get("key_facts") or []
check("память обновлена", "маникюр" in facts and "старый факт" in facts, str(facts))
check("кредиты списаны", charged and charged[0]["prompt_tokens"] == 10)
lease = SessionLocal().execute(text("SELECT ai_busy_until FROM agent_contacts WHERE id = :c"), {"c": c1_id}).scalar()
check("аренда клиента отпущена", lease is None or lease < datetime.utcnow())

# ── разбор сообщения: без CRM-инструментов, ставит отметку ──
from backend.services.agent_orchestrator import PostCallOrchestrator  # noqa: E402


class FakeReply:
    def __init__(self):
        self.tools = None

    async def chat_completion(self, model, messages, tools=None, temperature=None, **kw):
        if self.tools is None:
            self.tools = [t["function"]["name"] for t in tools or []]
            self.input = messages[-1]["content"]
        return {"usage": {"prompt_tokens": 1, "completion_tokens": 1}, "choices": [{"message": {"content": "ok"}}]}


fr = FakeReply()
import backend.services.agent_orchestrator as orch  # noqa: E402
orch.get_openrouter_client = lambda: fr
orch.CreditService.precheck = classmethod(lambda cls, d, uu: None)
s = SessionLocal()
contact = s.query(AgentContact).filter(AgentContact.id == c2_id).first()
s.execute(text("UPDATE agent_contacts SET memory = memory - 'crm_sync' WHERE id = :c"), {"c": c2_id})
s.commit()
call = AgentCall(agent_config_id=agent.id, user_id=u.id, agent_contact_id=contact.id, status="calling",
                 direction="inbound", postcall_log={"call_direction": "whatsapp_inbound"})
s.add(call)
s.commit()
ag = s.query(AgentConfig).filter(AgentConfig.id == agent.id).first()
uu = s.query(User).filter(User.id == u.id).first()
try:
    asyncio.run(PostCallOrchestrator()._analyze_v3_body(call, contact, ag, uu, None, 'Клиент написал в WhatsApp: "Здравствуйте"',
                                                       "answered", 0, s, "whatsapp_inbound"))
except Exception as e:
    check("разбор сообщения без ошибок", False, repr(e))
check("в разборе сообщения нет update_contact_memory / move_contact_stage",
      fr.tools is not None and "update_contact_memory" not in fr.tools and "move_contact_stage" not in fr.tools,
      str(fr.tools))
check("модели сказано: только ответь", "СЕЙЧАС ТОЛЬКО ОТВЕТЬ КЛИЕНТУ" in (getattr(fr, "input", "") or ""))
m2 = mem(c2_id).get("crm_sync") or {}
check("после ответа стоит отметка «обновить карточку»", m2.get("pending_at") and m2.get("direction") == "whatsapp_inbound"
      and m2.get("due") is False, str(m2))

(openrouter_client.get_openrouter_client, credit_service.CreditService.precheck,
 credit_service.CreditService.charge, agent_tools.execute_tool) = orig
print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
