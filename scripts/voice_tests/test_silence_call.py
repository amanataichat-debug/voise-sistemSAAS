"""Клиент замолчал в переписке → звонок → владельцу; итог записи целиком; время «рядом» и весь день (30.11.2026).

Нужен PostgreSQL: SILENCE_TEST_DATABASE_URL. Без него — SKIP.
"""
import asyncio
import json
import os
import sys
from datetime import date, datetime, time, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("SILENCE_TEST_DATABASE_URL")
if not PG:
    print("SKIP: SILENCE_TEST_DATABASE_URL не задан")
    print("ПРОВАЛОВ: 0")
    sys.exit(0)
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG, PRODUCTION="true", OPENAI_API_KEY="k",
                  JWT_SECRET_KEY="silence-test-secret-0123456789abcdef")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from sqlalchemy import text  # noqa: E402
from backend.db.session import engine, SessionLocal  # noqa: E402
from backend.models.base import Base  # noqa: E402
import backend.models  # noqa: E402,F401
from backend.models.user import User  # noqa: E402
from backend.models.subscription import SubscriptionPlan  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.agent_contact import AgentContact  # noqa: E402
from backend.models.agent_knowledge import AgentKnowledgeEntry  # noqa: E402
from backend.models.agent_whatsapp import AgentWhatsAppMessage  # noqa: E402
from backend.models.task import Task, TaskStatus  # noqa: E402
from backend.services import booking_service as bs  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
import app as app_module  # noqa: E402
app_module.ensure_booking_tables()
app_module.ensure_branding_columns()
db = SessionLocal()
B = bs.BISHKEK

plan = SubscriptionPlan(code="profi", name="Profi", price=5990, max_assistants=3, description="p", is_active=True)
db.add(plan)
db.flush()
u = User(email="spa@kg.kg", password_hash="x", email_verified=True, first_name="Тай", company_name="Тай Сабай",
         subscription_plan_id=plan.id, subscription_end_date=datetime.now(timezone.utc) + timedelta(days=20),
         business_niche="massage_spa", business_profile={"modules": {"booking": True}})
db.add(u)
db.flush()
agent = AgentConfig(user_id=u.id, name="Дария", silence_call_minutes=60, call_window_enabled=False)
db.add(agent)
db.flush()
svc = AgentKnowledgeEntry(user_id=u.id, agent_config_id=agent.id, kind="product", title="Тайский массаж", body="",
                          price=2500, duration_min=60)
db.add(svc)
db.commit()

# ── запись: время рядом с желаемым, весь день, итог целиком ──
from backend.services import booking_tools  # noqa: E402
page = bs.get_page(db, u)
page.settings = dict(page.settings or {}, address="Чуйкова 132в")
master = bs.ensure_resources(db, u)[0]
master.schedule = {d: [["10:00", "22:00"]] for d in bs.DAYS}
db.commit()
day = (datetime.now(B) + timedelta(days=2)).date()
for hm in ("14:00", "15:00", "16:00"):      # 14–17 занято
    bs.create_booking(db, u, start=datetime.combine(day, time.fromisoformat(hm), B).isoformat(),
                      resource_id=master.id, client_name="Занято", source="owner")
db.commit()
client = AgentContact(user_id=u.id, agent_config_id=agent.id, name="Айгерим", phone="+996558105606", status="new")
db.add(client)
db.commit()
ctx = {"surface": "postcall", "current_contact_id": str(client.id), "user": u, "user_id": str(u.id),
       "agent_config_id": str(agent.id), "call_direction": "whatsapp_inbound"}


def tool(name, args):
    return json.loads(asyncio.run(booking_tools.execute(name, args, ctx, db)))


out = tool("find_booking_slots", {"service": "тайский", "date": day.isoformat(), "time": "в 3"})
times = [bs.to_local(bs.parse_start(s["start"])).strftime("%H:%M") for s in out.get("slots", [])]
check("время «в 3» занято → ближайшие до и после, «мастера заняты»", "13:00" in times and "17:00" in times
      and "15:00" not in times and "заняты" in (out.get("note") or ""), (times, out.get("note")))
out = tool("find_booking_slots", {"service": "тайский", "date": day.isoformat(), "time": "после 18"})
times = [bs.to_local(bs.parse_start(s["start"])).strftime("%H:%M") for s in out.get("slots", [])]
check("«после 18» → окна с 18:00", times and all(t >= "18:00" for t in times), times)
out = tool("find_booking_slots", {"service": "тайский", "date": day.isoformat(), "all_day": True})
lst = (out.get("day_list") or "").split("\n")
check("весь день столбиком: без занятых 14–17, последнее окно 21:00", lst and "10:00" in lst and "14:00" not in lst
      and "16:30" not in lst and lst[-1] == "21:00", lst)
out = tool("create_booking", {"service": "тайский", "start": datetime.combine(day, time(18, 0), B).isoformat()})
card = out.get("card") or ""
check("итог записи целиком: услуга, длительность, когда, цена, адрес", out.get("needs_confirmation")
      and "Услуга: Тайский массаж (1 ч)" in card and "18:00–19:00" in card and "Стоимость: 2 500 сом" in card
      and "Адрес: Чуйкова 132в" in card and card.count("\n") >= 3, card)
check("подсказка модели: отправить card целиком", "card целиком" in (out.get("next") or ""), out.get("next"))

# ── звонок 91293eef: визит из двух услуг «завтра в 23:00», быстро ──
import time as _time  # noqa: E402
neck = AgentKnowledgeEntry(user_id=u.id, agent_config_id=agent.id, kind="product", title="Шейно-позвоночниковый массаж",
                           body="", price=1800, duration_min=30, prep_min=10, after_min=10)
heal = AgentKnowledgeEntry(user_id=u.id, agent_config_id=agent.id, kind="product", title="Лечебный массаж", body="",
                           price=2500, duration_min=60, prep_min=10, after_min=10)
db.add_all([neck, heal])
from backend.models.booking import BookingResource as _BR  # noqa: E402
master2 = _BR(user_id=u.id, name="Азиза", color="#2a5ce8", position=1, days_off=[],
                             schedule={d: [["10:00", "00:00"]] for d in bs.DAYS})
db.add(master2)
master.schedule = {d: [["10:00", "00:00"]] for d in bs.DAYS}
db.commit()
from backend.functions.booking_voice import FindBookingSlotsFunction  # noqa: E402
vctx = {"assistant_config": type("A", (), {"user_id": u.id, "id": None})()}
args = {"services": ["Шейно-позвоночниковый массаж", "Лечебный массаж"], "date": day.isoformat(), "time": "23:00"}
t0 = _time.monotonic()
res = asyncio.run(FindBookingSlotsFunction.execute(args, vctx))
took = _time.monotonic() - t0
check("визит до 00:00: на 23:00 не успеваем — причина и последнее начало", res.get("ok") and
      "не успеваем до конца рабочего времени" in (res.get("note") or "") and "22:" in (res.get("note") or ""),
      (res.get("note"), [x["say"] for x in res.get("slots", [])]))
check("поиск визита быстрый (было 11–25 с)", took < 3.0, round(took, 2))
for m in (master, master2):
    m.schedule = {d: [["10:00", "03:00"]] for d in bs.DAYS}
db.commit()
res = asyncio.run(FindBookingSlotsFunction.execute(args, vctx))
says = [x["say"] for x in res.get("slots", [])]
check("смена до 03:00: 23:00 есть", res.get("ok") and any("23:00" in x for x in says), (says, res.get("note")))
args2 = dict(args, time="12 ночи")
res = asyncio.run(FindBookingSlotsFunction.execute(args2, vctx))
says = [x["say"] for x in res.get("slots", [])]
check("«12 ночи» = полночь, а не полдень", any(" 00:00" in x for x in says) and not any(" 12:00" in x for x in says), says)
out = tool("find_booking_slots", {"services": ["шейно", "лечебный"], "date": day.isoformat(), "time": "23:00"})
check("в переписке визит тоже понимает время", out.get("ok") and out["slots"]
      and bs.to_local(bs.parse_start(out["slots"][0]["start"])).strftime("%H:%M") == "23:00", out.get("slots", [])[:1])

# ── клиент замолчал ──
from backend.services import silence_call  # noqa: E402
now = datetime.utcnow()


def msg(direction, body, minutes_ago, sent_by=None):
    db.add(AgentWhatsAppMessage(agent_config_id=agent.id, agent_contact_id=client.id, direction=direction, body=body,
                                sent_by=sent_by, created_at=now - timedelta(minutes=minutes_ago)))
    db.commit()


msg("inbound", "Хочу на массаж по акции", 70)
msg("outbound", "Есть сегодня в 18:00 или в 19:30. Какое удобнее?", 30)
check("молчит 30 мин при настройке 60 → ещё ждём", silence_call.due(db, agent, client, now) is None)
info = silence_call.due(db, agent, client, now + timedelta(minutes=35))
check("молчит 65 мин → пора звонить", info is not None and info["channel"] == "whatsapp" and "18:00" in info["text"], info)
check("ответил клиент — не звоним", silence_call.due(db, agent, client, now + timedelta(minutes=35)) is not None)
first_claim = silence_call.claim(db, client, info["anchor"], "pending", info["prev"])
second_claim = silence_call.claim(db, client, info["anchor"], "pending", info["prev"])   # другой воркер, то же решение
db.refresh(client)
check("одно молчание забирает только один воркер", first_claim and not second_claim, (first_claim, second_claim, client.memory))
check("по этому молчанию второй раз не звоним", silence_call.due(db, agent, client, now + timedelta(minutes=35)) is None)

msg("inbound", "А можно в 19:30?", 20)
check("клиент написал последним → звонить не надо", silence_call.due(db, agent, client, now + timedelta(minutes=90)) is None)
msg("outbound", "Записываю?", 10, sent_by="owner")
check("последним писал владелец → не звоним", silence_call.due(db, agent, client, now + timedelta(minutes=90)) is None)

# звонить нельзя (номер не О!, звонков WhatsApp нет) → сразу владельцу
sent = []


async def fake_notify(db_, agent_, contact_, text_):
    sent.append(text_)

silence_call.notify_owner = fake_notify
msg("outbound", "Хорошо, ждём ответа", 1)
info = silence_call.due(db, agent, client, now + timedelta(minutes=70))
check("новое молчание после нового ответа бота", info is not None)
outcome = asyncio.run(silence_call.handle(db, agent, u, client, info))
check("позвонить нельзя → сообщение владельцу", outcome == "owner" and sent and "не отвечает" in sent[0], (outcome, sent[:1]))

# звонить можно → задача на звонок с пометкой, сначала WhatsApp
client.phone = "+996700123456"       # О!
db.commit()
from backend.services import agent_tools  # noqa: E402
orig = agent_tools.agent_can_call_contact
agent_tools.agent_can_call_contact = lambda db_, user_, contact_, **kw: (True, "")
from backend.models import sip_gateway as sg  # noqa: E402
outcome = asyncio.run(silence_call.handle(db, agent, u, client, dict(info, anchor="a2")))
task = db.query(Task).filter(Task.agent_contact_id == client.id, Task.status == TaskStatus.SCHEDULED).first()
check("звонить можно → задача на звонок, WhatsApp первым, с пометкой", outcome == "call" and task is not None
      and task.call_route == "wa_first" and silence_call.is_silence_task(task),
      (outcome, getattr(task, "call_route", None)))
agent_tools.agent_can_call_contact = orig

# не взял → владельцу, без автоповтора
sent.clear()
asyncio.run(silence_call.after_missed(db, agent, client, task))
db.refresh(client)
check("не взял → владельцу и «свяжитесь сами» в карточке", sent and "не вышел на связь" in sent[0]
      and "свяжитесь" in (client.next_step_text or "").lower(), sent[:1])
check("нет этапа «Не ответили» — этап не меняется", client.status == "new", client.status)

# 03.12.2026 (Анри): этап «Не ответили» есть → туда; клиент написал сам → снова «В работе»; КП — без касаний
from backend.core.pipeline_stages import AGENT_CONTACT_STAGES, save_agent_stages  # noqa: E402
from backend.services import sales_funnel  # noqa: E402
_stages = [dict(s) for s in AGENT_CONTACT_STAGES]
_stages.insert(2, {"key": "thinking", "label": "Думает", "kind": "open"})
_stages.insert(3, {"key": "no_answer", "label": "Не ответили", "color": "#F59E0B", "kind": "lost"})
save_agent_stages(agent, _stages)
client.status = "active"
db.commit()
sent.clear()
asyncio.run(silence_call.after_missed(db, agent, client, task))
db.refresh(client)
check("не взял → карточка в «Не ответили», «ждём, когда напишет сам», владельцу — что агент больше не пишет",
      client.status == "no_answer" and (client.memory or {}).get("lost_by") == "no_reply"
      and "ждём" in (client.next_step_text or "") and sent and "Не ответили" in sent[0]
      and "больше не звонит и не пишет" in sent[0], (client.status, client.next_step_text, sent[:1]))
from backend.services import call_stop  # noqa: E402
check("«Не ответили» — закрытый этап: агент сам не звонит", bool(call_stop.stage_label_if_closed(client, agent)))
check("в «Не ответили» по тому же молчанию не звоним", silence_call.due(db, agent, client, now + timedelta(hours=3)) is None)
sales_funnel.on_client_message(db, agent, client)
db.refresh(client)
check("клиент написал сам → снова «В работе», причина отказа снята",
      client.status == "active" and not client.lost_reason and "lost_by" not in (client.memory or {}),
      (client.status, client.lost_reason))
client.status = "no_answer"     # владелец сам перетащил в «Не ответили»
db.commit()
sales_funnel.on_client_message(db, agent, client)
db.refresh(client)
check("перетащен в «Не ответили» вручную, написал → «В работе»", client.status == "active", client.status)
client.status = "success"
db.commit()
check("закрытую карточку (Успех) в «Не ответили» не переводим", sales_funnel.move_no_answer(agent, client) is None
      and client.status == "success")
client.status = "active"
db.commit()
from backend.services import call_policy  # noqa: E402
check("салон / «один звонок»: дожима нет", call_policy.no_followups(agent))
st = sales_funnel.on_proposal_sent(db, agent, client)
db.refresh(client)
check("КП ушло при «один звонок» → «Думает» без касаний (ни nurture, ни даты касания)",
      st == "thinking" and client.status == "thinking" and "nurture" not in (client.memory or {})
      and client.next_step_at is None and "ждём" in (client.next_step_text or ""), (st, client.next_step_text))

# 03.12.2026 (владелец): «клиент сказал „давайте я попозже“, „я сам позвоню“ — ждём; назвал время — агент ставит
# звонок на это время; не взял — всё, ждём». Звонок «клиент замолчал» в этих случаях не нужен.
agent.silence_call_minutes = 30
db.commit()


def new_client(name, phone):
    c = AgentContact(user_id=u.id, agent_config_id=agent.id, name=name, phone=phone, status="active")
    db.add(c)
    db.commit()
    return c


def wmsg(c, direction, body, minutes_ago, sent_by=None):
    db.add(AgentWhatsAppMessage(agent_config_id=agent.id, agent_contact_id=c.id, direction=direction, body=body,
                                sent_by=sent_by, created_at=now - timedelta(minutes=minutes_ago)))
    db.commit()


c_self = new_client("Айгуль", "+996700111001")
wmsg(c_self, "inbound", "Давайте я сам позвоню попозже", 50)
wmsg(c_self, "outbound", "Хорошо, будем ждать вашего звонка", 45)
check("«я сам позвоню» → звонок «замолчал» не ставим", silence_call.due(db, agent, c_self, now) is None)
c_later = new_client("Бакыт", "+996700111002")
wmsg(c_later, "inbound", "Сейчас на работе, подумаю", 50)
wmsg(c_later, "outbound", "Конечно, пишите, когда будет удобно", 45)
check("«на работе, подумаю» → ждём", silence_call.due(db, agent, c_later, now) is None)
c_ky = new_client("Нурлан", "+996700111003")
wmsg(c_ky, "inbound", "Кийин өзүм чалам", 50)
wmsg(c_ky, "outbound", "Макул, күтөбүз", 45)
check("«кийин өзүм чалам» → ждём", silence_call.due(db, agent, c_ky, now) is None)
c_time = new_client("Жылдыз", "+996700111004")
wmsg(c_time, "inbound", "Позвоните мне через 2 часа", 50)
wmsg(c_time, "outbound", "Хорошо, позвоню в 16:00", 45)
check("клиент сам назвал время звонка → «замолчал» не звоним (звонок на его время ставит агент)",
      silence_call.due(db, agent, c_time, now) is None)
# заказ оформлен — бот пишет последним («заказ принят»), но звонить «замолчал» нельзя (04.12.2026, суши)
from backend.models.order import Order  # noqa: E402
c_order = new_client("Айбек", "+996700111006")
wmsg(c_order, "inbound", "Да, всё верно, наличными", 50)
wmsg(c_order, "outbound", "Спасибо! Заказ № 1001 передали на кухню", 45)
check("заказа нет → молчание после ответа бота = звонок", silence_call.due(db, agent, c_order, now) is not None)
_o = Order(user_id=u.id, number=1001, contact_id=c_order.id, status="new",
           items=[{"title": "Сет ЮМИ", "qty": 1, "price": 1340}], subtotal=1340, total=1340,
           created_at=now - timedelta(minutes=46))
db.add(_o)
db.commit()
check("клиент оформил заказ → «замолчал» не звоним", silence_call.due(db, agent, c_order, now) is None)
_o.status = "cancelled"
db.commit()
check("заказ отменён → снова как обычное молчание", silence_call.due(db, agent, c_order, now) is not None)
db.delete(_o)
db.commit()
c_plain = new_client("Сезим", "+996700111005")
wmsg(c_plain, "inbound", "Сколько стоит массаж спины?", 50)
wmsg(c_plain, "outbound", "1 500 сом за 40 минут. Записать вас?", 45)
check("обычное молчание после ответа бота → звоним один раз", silence_call.due(db, agent, c_plain, now) is not None)
# после его сообщения уже был звонок (по его просьбе — взял или нет) → второй не ставим
_t = Task(is_agent_task=True, agent_contact_id=c_plain.id, user_id=u.id, status=TaskStatus.COMPLETED,
          scheduled_time=now - timedelta(minutes=40), title="Звонок по просьбе клиента",
          description=call_policy.CLIENT_ASKED_MARK)
db.add(_t)
db.flush()
db.add(sg.SipCall(direction="outbound", status="completed", user_id=u.id, task_id=_t.id, to_number="+996700111005",
                  created_at=now - timedelta(minutes=40)))
db.commit()
check("после сообщения клиента уже звонили → «замолчал» второй раз не звоним",
      silence_call.due(db, agent, c_plain, now) is None)
sent.clear()
asyncio.run(silence_call.after_missed(db, agent, c_plain, _t))
db.refresh(c_plain)
check("звонок по просьбе клиента не взяли → «Не ответили», владельцу «просил позвонить»",
      c_plain.status == "no_answer" and sent and "Просил позвонить" in sent[0], (c_plain.status, sent[:1]))

# выключено → не звоним
agent.silence_call_minutes = 0
db.commit()
check("настройка выключена → не звоним", silence_call.due(db, agent, client, now + timedelta(hours=3)) is None)

# API: поле сохраняется
from fastapi.testclient import TestClient  # noqa: E402
from backend.core.security import create_jwt_token  # noqa: E402
cl = TestClient(app_module.app, raise_server_exceptions=False)
H = {"Authorization": f"Bearer {create_jwt_token(u.id)}"}
r = cl.put(f"/api/agent/?agent_id={agent.id}", headers=H, json={"silence_call_minutes": 120})
r2 = cl.get(f"/api/agent/?agent_id={agent.id}", headers=H)
check("API: настройка сохраняется и отдаётся", r.status_code == 200 and r2.json().get("silence_call_minutes") == 120,
      (r.status_code, r.text[:150], r2.text[:100]))

print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
