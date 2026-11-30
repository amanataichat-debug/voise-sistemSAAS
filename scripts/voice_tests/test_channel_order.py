"""
Порядок каналов звонка агента (30.11.2026, решение владельца).

Новые клиенты (wa_first, по умолчанию): сначала звонок в WhatsApp, не взяли — сразу обычный звонок на О!.
Обзвон базы (o_first, по умолчанию у bulk_schedule_calls): сначала О!, не взяли — звонок в WhatsApp.

Часть 1 (без базы): выбор канала по порядку, параметр channel_order у инструментов.
Часть 2 (PostgreSQL, CHANNEL_ORDER_TEST_DATABASE_URL): недозвон по первому каналу → задача на второй
(call_retry), повторно не переключается, закрытый этап — без перехода, планировщик не переносит переход.

  CHANNEL_ORDER_TEST_DATABASE_URL=postgresql://… python scripts/voice_tests/test_channel_order.py
"""
import asyncio
import os
import sys
import types
import uuid
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("CHANNEL_ORDER_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "postgresql://u:p@localhost/none",
                  PRODUCTION="false", JWT_SECRET_KEY="channel-order-test-secret")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")
import backend.core.config  # noqa: E402,F401

from backend.services import wa_call_service as wcs  # noqa: E402
from backend.services import agent_tools as at  # noqa: E402

FAILS = []


def check(name, cond, info=""):
    print(("OK   " if cond else "FAIL ") + name + ("" if cond else f" — {info}"))
    if not cond:
        FAILS.append(name)


# ============================================================ часть 1
ACC = types.SimpleNamespace(id="acc")
state = {"wa": True}
wcs.whatsapp_route = lambda db, agent_id, phone, require_history=True: ((ACC, None) if state["wa"] else (None, None))

o_client = types.SimpleNamespace(phone="+996700111222", memory={}, alt_phones=None, call_phone=None, agent_config_id="a")
mega = types.SimpleNamespace(phone="+996555123456", memory={}, alt_phones=None, call_phone=None, agent_config_id="a")

ch = lambda c, route=None: wcs.choose_outbound_channel(None, "a", c, route=route)[0]  # noqa: E731
check("новый клиент на О!: сначала WhatsApp", ch(o_client) == "whatsapp")
check("новый клиент на О!, WhatsApp недоступен: О!", (state.update(wa=False) or ch(o_client)) == "sip")
state["wa"] = True
check("обзвон базы (o_first): клиент на О! — оператор", ch(o_client, "o_first") == "sip")
check("обзвон базы, клиент не на О!: WhatsApp", ch(mega, "o_first") == "whatsapp")
check("переход на О! (o_fallback): оператор", ch(o_client, "o_fallback") == "sip")
check("переход на О! у номера не О!: никуда", ch(mega, "o_fallback") is None)
check("переход на WhatsApp (wa_fallback): WhatsApp", ch(o_client, "wa_fallback") == "whatsapp")
state["wa"] = False
check("переход на WhatsApp без аккаунта: никуда, не О!", ch(o_client, "wa_fallback") is None)
check("не О! и без WhatsApp: звонить некуда", ch(mega) is None)
state["wa"] = True

check("channel_order: по умолчанию WhatsApp первым", at.call_route_from_args({}) == "wa_first")
check("channel_order o_first", at.call_route_from_args({"channel_order": "o_first"}) == "o_first")
check("bulk: по умолчанию О! первым", at.call_route_from_args({}, default="o_first") == "o_first")
check("bulk с whatsapp_first", at.call_route_from_args({"channel_order": "whatsapp_first"}, default="o_first") == "wa_first")
for name in ("create_agent_task", "trigger_immediate_call", "bulk_schedule_calls"):
    schemas = [t for t in at.AGENT_CHAT_TOOLS + at.AGENT_POSTCALL_TOOLS if t.get("name") == name]
    check(f"{name}: параметр channel_order у модели",
          schemas and all("channel_order" in t["parameters"]["properties"] for t in schemas), name)
src_sched = open(os.path.join(ROOT, "backend/core/task_scheduler.py"), encoding="utf-8").read()
check("планировщик передаёт порядок каналов задачи", 'getattr(task, "call_route", None)' in src_sched)
check("переход на второй канал не переносится окном и анти-долбёжем", "channel_switch" in src_sched)

# ============================================================ часть 2
if not PG:
    print("SKIP часть 2: CHANNEL_ORDER_TEST_DATABASE_URL не задан")
else:
    from sqlalchemy import text
    from backend.db.session import SessionLocal, engine
    from backend.models.base import Base
    import backend.models  # noqa: F401
    from backend.models.user import User
    from backend.models.agent_config import AgentConfig
    from backend.models.agent_contact import AgentContact
    from backend.models.eleven_assistant import ElevenAssistantConfig
    from backend.models.sip_gateway import SipCall, SipCallStatus
    from backend.models.task import Task, TaskStatus
    from backend.services import call_retry
    from backend.services.sip_gateway_service import SipGatewayService

    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
    Base.metadata.create_all(engine)
    import app as app_module
    app_module.ensure_inbox_schema()
    app_module.ensure_inbox_schema()  # идемпотентно

    User.agent_mode = lambda self: "full"
    numbers = {"ok": True}
    SipGatewayService.outbound_number_for_user = staticmethod(
        lambda db, uid, pref=None: (object() if numbers["ok"] else None))

    db = SessionLocal()
    owner = User(email="order@voksy.kg", password_hash="x", is_active=True)
    db.add(owner); db.flush()
    card = ElevenAssistantConfig(user_id=owner.id, name="Голос", voice_engine="gpt_live", live_voice="cedar", is_active=True)
    db.add(card); db.flush()
    agent = AgentConfig(user_id=owner.id, name="Анри", is_active=True, assistant_type="eleven", eleven_assistant_id=card.id)
    db.add(agent); db.flush()

    def contact(name, phone, status="active"):
        c = AgentContact(user_id=owner.id, agent_config_id=agent.id, name=name, phone=phone, status=status)
        db.add(c); db.flush()
        return c

    def missed(c, route, whatsapp, minutes_ago=3):
        t = Task(is_agent_task=True, agent_contact_id=c.id, user_id=owner.id, status=TaskStatus.COMPLETED,
                 scheduled_time=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago + 1),
                 title="Звонок", call_route=route, eleven_assistant_id=card.id)
        db.add(t); db.flush()
        meta = {"channel": "whatsapp"} if whatsapp else {}
        db.add(SipCall(id=uuid.uuid4(), gateway_id="g", direction="outbound", status=SipCallStatus.FAILED,
                       user_id=owner.id, task_id=t.id, assistant_type="eleven", assistant_id=card.id,
                       did="996700000000", to_number=c.phone.lstrip("+"), call_metadata=meta,
                       created_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)))
        db.commit()

    def scheduled(c):
        return db.query(Task).filter(Task.agent_contact_id == c.id, Task.status == TaskStatus.SCHEDULED).all()

    run = lambda c: asyncio.run(call_retry.ensure_retry_after_no_answer(db, agent, c, owner, ""))  # noqa: E731

    a = contact("Айбек", "+996700111222")
    missed(a, "wa_first", whatsapp=True)
    r = run(a)
    rows = scheduled(a)
    check("новый клиент: WhatsApp не взял → сразу звонок на О!",
          r and r.get("channel_switch") == "o_fallback" and len(rows) == 1 and rows[0].call_route == "o_fallback", (r, rows))
    when = rows[0].scheduled_time if rows else None
    if when is not None and when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    check("переход — через пару минут, а не завтра",
          when and when - datetime.now(timezone.utc) < timedelta(minutes=5), when)

    # О! тоже не взял → переходов больше нет, дальше обычный повтор
    rows[0].status = TaskStatus.COMPLETED; db.commit()
    missed(a, "o_fallback", whatsapp=False, minutes_ago=1)
    r = run(a)
    check("после второго канала не переключаемся снова", not (r or {}).get("channel_switch"), r)

    b = contact("Бакыт", "+996700333444")
    missed(b, "o_first", whatsapp=False)
    r = run(b)
    rows = scheduled(b)
    check("обзвон базы: О! не взял → звонок в WhatsApp",
          r and r.get("channel_switch") == "wa_fallback" and rows and rows[0].call_route == "wa_fallback", (r, rows))

    c = contact("Нурлан", "+996555123456")
    missed(c, "wa_first", whatsapp=True)
    r = run(c)
    check("номер не О!: на оператора не переключаемся", not (r or {}).get("channel_switch"), r)

    d = contact("Динара", "+996700555666", status="success")
    missed(d, "wa_first", whatsapp=True)
    check("клиент в «Успехе»: никакого перехода", run(d) is None and not scheduled(d))

    e = contact("Эрлан", "+996700777888")
    missed(e, "wa_first", whatsapp=True, minutes_ago=90)
    r = run(e)
    check("старый недозвон (90 мин назад): без перехода", not (r or {}).get("channel_switch"), r)

    numbers["ok"] = False
    f = contact("Фарида", "+996700999000")
    missed(f, "wa_first", whatsapp=True)
    r = run(f)
    check("нет номера для исходящих на О!: без перехода", not (r or {}).get("channel_switch"), r)
    db.close()

print(f"\n{'ВСЁ ОК' if not FAILS else f'ПРОВАЛОВ: {len(FAILS)}'}")
sys.exit(1 if FAILS else 0)
