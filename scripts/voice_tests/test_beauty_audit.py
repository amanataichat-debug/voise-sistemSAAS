"""Аудит Voksy Beauty (29.11.2026): исправленные места записи ботом и голосом.

Часть 1 (без базы): даты словами — «послезавтра», «в субботу», «эртең», «ишемби», «5.12».
Часть 2 (PostgreSQL, BEAUTY_AUDIT_TEST_DATABASE_URL; база БУДЕТ ОЧИЩЕНА):
- в разборе переписки бот не может перенести или отменить запись ДРУГОГО клиента по id;
- перенос визита из двух услуг ботом сдвигает обе услуги (раньше визит разваливался);
- услуга «только через администратора» — бот говорит это, а не «нет свободного времени»;
- голосовой find_booking_slots: неизвестная услуга / мастер — понятная ошибка со списком, а не время «на что-нибудь»;
- «да» клиента на сообщение владельца не подтверждает итог записи бота;
- промпт звонка салона содержит мастеров с графиком; get_staff отдаёт график словами.
"""
import asyncio
import json
import os
import sys
import uuid
from datetime import date, datetime, time, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("BEAUTY_AUDIT_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "postgresql://u:p@localhost/none",
                  PRODUCTION="true", OPENAI_API_KEY="k", JWT_SECRET_KEY="beauty-audit-secret-0123456789abcdef")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from backend.services import booking_service as bs  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    if cond:
        print(f"PASS {name}")
    else:
        failures += 1
        print(f"FAIL {name}  {str(extra)[:300]}")


today = bs.to_local(bs.now_utc()).date()
check("дата: послезавтра", bs.parse_day("послезавтра") == today + timedelta(days=2))
check("дата: эртең = завтра", bs.parse_day("эртең") == today + timedelta(days=1))
sat = bs.parse_day("в субботу")
check("дата: в субботу / ишемби — ближайшая суббота", sat.weekday() == 5 and 0 <= (sat - today).days < 7
      and bs.parse_day("ишемби") == sat)
d512 = bs.parse_day("5.12")
check("дата: 5.12 — 5 декабря (не в прошлом)", d512.day == 5 and d512.month == 12 and d512 >= today - timedelta(days=1))
try:
    bs.parse_day("когда-нибудь")
    check("дата: непонятное — понятная ошибка", False)
except bs.BookingError as e:
    check("дата: непонятное — понятная ошибка", "завтра" in str(e))

if not PG:
    print("SKIP часть 2: BEAUTY_AUDIT_TEST_DATABASE_URL не задан")
    print(f"ПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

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
from backend.models.booking import Booking  # noqa: E402
from backend.services import agent_tools, salon_ai_tools, booking_confirm as bc  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
import app as app_module  # noqa: E402
app_module.ensure_booking_tables()
app_module.ensure_user_profile_columns()
db = SessionLocal()
B = bs.BISHKEK

d0 = today + timedelta(days=2)
while d0.weekday() != 2:
    d0 += timedelta(days=1)
WED, THU = d0, d0 + timedelta(days=1)


def at(day, hm):
    return datetime.combine(day, time.fromisoformat(hm), B).astimezone(timezone.utc)


plan = SubscriptionPlan(code="beauty_pro", name="Beauty Pro", price=5990, max_assistants=10, description="p",
                        is_active=True, product="beauty", limits={"staff": 20, "agent_mode": "full", "credits_month": 10000})
db.add(plan)
db.flush()
u = User(email="audit@kg.kg", password_hash="x", email_verified=True, first_name="Айдана", company_name="Салон",
         subscription_plan_id=plan.id, subscription_end_date=bs.now_utc() + timedelta(days=20),
         business_niche="beauty_salon", business_profile={"answers": {}})
db.add(u)
db.flush()
agent = AgentConfig(user_id=u.id, name="Администратор", is_active=True)
db.add(agent)
db.flush()
from backend.services.business_profile import apply_to_agent  # noqa: E402
apply_to_agent(db, u, agent)
nails = AgentKnowledgeEntry(user_id=u.id, agent_config_id=agent.id, kind="product", title="Маникюр", body="",
                            price=1200, duration_min=60, collection="Ногти")
brows = AgentKnowledgeEntry(user_id=u.id, agent_config_id=agent.id, kind="product", title="Брови", body="",
                            price=600, duration_min=30, collection="Брови")
vip = AgentKnowledgeEntry(user_id=u.id, agent_config_id=agent.id, kind="product", title="Свадебный образ", body="",
                          price=9000, duration_min=120, collection="Образы", online_booking=False)
me = AgentContact(user_id=u.id, agent_config_id=agent.id, name="Нурай", phone="+996555111222", status="new")
other = AgentContact(user_id=u.id, agent_config_id=agent.id, name="Чужая", phone="+996555000999", status="new")
db.add_all([nails, brows, vip, me, other])
db.commit()
user = db.query(User).get(u.id)
masters = bs.ensure_resources(db, user)
m1 = masters[0]
m1.name, m1.role = "Айгуль", "Мастер маникюра"
m1.schedule = {d: [["09:00", "19:00"]] for d in ("mon", "tue", "wed", "thu", "fri", "sat")}
db.commit()


def ctx(contact=me):
    return {"agent_config_id": str(agent.id), "user_id": str(u.id), "user": db.query(User).get(u.id),
            "agent_config": agent, "surface": "postcall", "current_contact_id": str(contact.id),
            "call_direction": "whatsapp_inbound"}


def run(tool, args, c=None):
    return json.loads(asyncio.run(agent_tools.execute_tool(tool, args, c or ctx(), db)))


# ── чужая запись по id ──
theirs = bs.create_booking(db, user, start=at(WED, "10:00"), service_id=nails.id, resource_id=m1.id,
                           contact_id=other.id, client_name="Чужая", source="owner")
db.commit()
r = run("cancel_booking", {"booking_id": str(theirs.id)})
db.expire_all()
check("переписка: чужую запись по id отменить нельзя", not r.get("ok") and "другого клиента" in (r.get("error") or "")
      and db.query(Booking).get(theirs.id).status != "cancelled", r)
r = run("reschedule_booking", {"booking_id": str(theirs.id), "new_start": at(WED, "15:00").isoformat()})
check("переписка: чужую запись по id перенести нельзя", not r.get("ok") and "другого клиента" in (r.get("error") or ""), r)

# ── перенос визита целиком ──
parts = bs.create_visit(db, user, [{"service_id": str(nails.id), "resource_id": str(m1.id)},
                                   {"service_id": str(brows.id), "resource_id": str(m1.id)}], at(THU, "11:00"),
                        contact_id=me.id, client_name="Нурай", source="owner")
db.commit()
vid = parts[0].visit_id
gap = (bs._aw(parts[1].start_at) - bs._aw(parts[0].start_at))
r = run("reschedule_booking", {"booking_id": str(parts[0].id), "new_start": at(THU, "14:00").isoformat()})
check("перенос визита: первый шаг — итог и confirmation_id", r.get("needs_confirmation") or r.get("confirmation_id"), r)
db.add(AgentWhatsAppMessage(agent_config_id=agent.id, agent_contact_id=me.id, direction="outbound",
                            body="Переношу на 14:00, всё верно?", created_at=datetime.utcnow() + timedelta(seconds=1)))
db.add(AgentWhatsAppMessage(agent_config_id=agent.id, agent_contact_id=me.id, direction="inbound", body="да",
                            created_at=datetime.utcnow() + timedelta(seconds=2)))
db.commit()
cid = r.get("confirmation_id")
r = run("reschedule_booking", {"booking_id": str(parts[0].id), "confirmation_id": cid})
db.expire_all()
rows = sorted(bs.visit_bookings(db, u.id, vid), key=lambda x: x.start_at)
check("перенос визита: обе услуги сдвинулись, порядок и промежуток сохранены",
      r.get("ok") and bs.to_local(rows[0].start_at).strftime("%H:%M") == "14:00"
      and bs._aw(rows[1].start_at) - bs._aw(rows[0].start_at) == gap, (r, [bs.fmt_local(x.start_at) for x in rows]))

# ── «только через администратора» ──
r = run("find_booking_slots", {"service": "свадебный образ", "date": WED.isoformat()})
check("услуга только через админа: бот это и говорит", r.get("ok") and "только администратор" in (r.get("note") or ""), r)

# ── голосовой поиск времени ──
from backend.functions.booking_voice import FindBookingSlotsFunction  # noqa: E402


class _AC:
    user_id = u.id


v = asyncio.run(FindBookingSlotsFunction.execute({"service": "татуаж губ"}, {"assistant_config": _AC()}))
check("голос: неизвестная услуга — ошибка со списком прайса", not v.get("ok") and "Маникюр" in v.get("services", []), v)
v = asyncio.run(FindBookingSlotsFunction.execute({"service": "маникюр", "master": "Зарина"}, {"assistant_config": _AC()}))
check("голос: неизвестный мастер — ошибка со списком мастеров", not v.get("ok") and "Айгуль" in v.get("masters", []), v)
v = asyncio.run(FindBookingSlotsFunction.execute({"service": "маникюр", "date": "послезавтра"}, {"assistant_config": _AC()}))
check("голос: «послезавтра» понимается, есть время и список мастеров", v.get("ok") and v["slots"] and v["masters"], v)
# второй мастер в тот же день — на окно видны оба, и подсказка: имя спросить, без book_appointment записи нет
m2 = bs.BookingResource(user_id=u.id, name="Нурсултан", role="Массажист", is_active=True,
                        schedule={d: [["09:00", "19:00"]] for d in ("mon", "tue", "wed", "thu", "fri", "sat")})
db.add(m2)
db.commit()
v = asyncio.run(FindBookingSlotsFunction.execute({"service": "маникюр", "date": "послезавтра"}, {"assistant_config": _AC()}))
check("голос: на время — все свободные мастера и подсказка записать функцией",
      v.get("ok") and any(len(s["free_masters"]) >= 2 for s in v["slots"]) and "book_appointment" in (v.get("note") or "")
      and "имя" in v["note"] and "Номер телефона не спрашивай" in v["note"], v)
v = asyncio.run(FindBookingSlotsFunction.execute({"service": "свадебный образ"}, {"assistant_config": _AC()}))
check("голос: услуга только через админа — без времени", not v.get("ok") and "администратор" in v.get("error", ""), v)

# ── «да» на сообщение владельца ≠ согласие на итог бота ──
msgs = [{"direction": "outbound", "sent_by": "owner", "body": "Здравствуйте! Как дела?"},
        {"direction": "inbound", "sent_by": None, "body": "да"}]
check("согласие: «да» в ответ владельцу итог бота не подтверждает", bc.consent_state(msgs)[0] == "not_shown")
msgs[0]["sent_by"] = None
check("согласие: «да» в ответ боту — подтверждено", bc.consent_state(msgs)[0] == "yes")

# ── мастера на звонке ──
from backend.services.agent_voice_context import build_voice_knowledge_block  # noqa: E402
block, stats = build_voice_knowledge_block(db, agent)
check("звонок: в «что знаешь наизусть» есть мастера с графиком", "## Мастера" in block and "Айгуль" in block
      and "пн–сб 09:00–19:00" in block and stats.get("masters"), block[-500:])
st = salon_ai_tools.get_staff(db, user)
check("get_staff: график мастера словами", st["ok"] and st["masters"][0].get("works", "").startswith("пн–сб"), st)

db.close()
print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
