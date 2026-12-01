"""Voksy Beauty — мастера и сотрудники (01.12.2026, ветка 0112-beauty-staff).

Живой салон (Тай Сабай): на «Сотрудниках» входы звались «Мастер 2/3/4», а в журнале — «Нурсултан»,
«Алина»; связь «вход ↔ мастер» видна была только в карточке мастера; «Создать вход мастеру» в карточке
вызывал несуществующую функцию — вход создавался, а пароль владелец не видел; у мастера не было графика
команды и уведомлений на телефон; владелец, открыв «как видит мастер», видел своё меню с кассой и кошельком.

Часть 1 (без базы): права мастера, служебные имена, письмо со входом, правила кабинета мастера в JS.
Часть 2 (PostgreSQL, BEAUTY_STAFF_TEST_DATABASE_URL):
- «Сотрудники» отдают мастеров и связку; выбор мастера при добавлении и в правке; один вход — один мастер;
- служебное имя «Мастер 2» берёт имя мастера (привязка, переименование мастера, починка при старте);
- вход мастеру из карточки берёт имя из черновика; пароль: свой / придумать; письмо — только с настоящим паролем;
- вход поддержки в кабинет Beauty-салона: добавить сотрудника можно (место в тарифе), платный тариф — 403;
- /api/booking/me/team: кто работает, отпуск, число записей без клиентов, свой график, администрация;
- «Мастер сам записывает» выключено — 403 мастеру, владелец записывает;
- push: подписка сотрудника хранит его id, уведомления владельца на телефон сотрудника не уходят;
- уведомления о записях (booking_alerts): новая от бота → мастеру, администратору и владельцу; записал владелец —
  не будим владельца; записал сам мастер — не будим мастера; отмена — мастеру; откатанная пробная запись — никому.
"""
import os
import re
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("BEAUTY_STAFF_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "postgresql://u:p@localhost/none",
                  PRODUCTION="true", OPENAI_API_KEY="k", JWT_SECRET_KEY="beauty-staff-secret-0123456789abcdef")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from backend.services import team_service as ts  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# ───────────────────────── часть 1 ─────────────────────────
A = ts.staff_allowed
check("мастеру: своя команда и уведомления", A(["booking_own"], "GET", "/api/booking/me/team")
      and A(["booking_own"], "GET", "/api/push/key") and A(["booking_own"], "POST", "/api/push/subscribe"))
check("мастеру закрыто: касса, финансы, кошелёк, журнал салона, сотрудники",
      not any(A(["booking_own"], m, p) for m, p in [("GET", "/api/cash/state"), ("GET", "/api/finance/summary"),
                                                    ("GET", "/api/wallet/balance"), ("GET", "/api/booking/overview"),
                                                    ("GET", "/api/team"), ("POST", "/api/team/x/password")]))
check("меню мастера — только «Мой день»", [s["id"] for s in ts.sections(["booking_own"])] == ["booking_own"])
check("служебные имена", ts.is_generic_name("Мастер 2") and ts.is_generic_name("мастер") and ts.is_generic_name("Master 3")
      and not ts.is_generic_name("Нурсултан") and not ts.is_generic_name("Мастер Айгуль"))


class _O:
    company_name, first_name, last_name, email = "Тай Сабай", "Айгерим", None, "o@x.kg"


class _M:
    name, email, permissions = "Нурсултан", "n@x.kg", ["booking_own"]


subj, html = ts.access_email(_O(), _M(), "kjxt-8934")
check("письмо: салон в теме, email, пароль, ссылка входа с email, приложение",
      "Тай Сабай" in subj and "n@x.kg" in html and "kjxt-8934" in html and "login.html?email=n%40x.kg" in html
      and "/app" in html and "записи" in html)

js = open(os.path.join(ROOT, "backend/static/booking/masters.js"), encoding="utf-8").read()
check("карточка мастера: окно пароля существует (раньше вызов несуществующей функции)",
      "function showPassword(" in js and "showPassword(res.data.member" in js and "/send-access" in js)
check("карточка мастера: вход берёт имя из черновика", "name: String(r.name || '').trim() || null" in js)
mjs = open(os.path.join(ROOT, "backend/static/master/master.js"), encoding="utf-8").read()
check("кабинет мастера: команда, push, без меню владельца в просмотре",
      "/api/booking/me/team" in mjs and "/api/push/subscribe" in mjs and "mc-previewing" in mjs and "can_book" in mjs)
tjs = open(os.path.join(ROOT, "backend/static/team/team.js"), encoding="utf-8").read()
check("«Сотрудники»: мастер в журнале, свой пароль, письмо", "Мастер в журнале" in tjs and "master_id" in tjs
      and "send_email" in tjs and "/send-access" in tjs and "tm-np" in tjs)

if not PG:
    print("SKIP: часть 2 — BEAUTY_STAFF_TEST_DATABASE_URL не задан")
    print(f"ПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

# ───────────────────────── часть 2: PostgreSQL ─────────────────────────
from sqlalchemy import text  # noqa: E402
from backend.db.session import engine, SessionLocal  # noqa: E402
from backend.models.base import Base  # noqa: E402
import backend.models  # noqa: E402,F401

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
    conn.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gist"))
Base.metadata.create_all(engine)

import app as app_module  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from backend.models.user import User  # noqa: E402
from backend.models.subscription import SubscriptionPlan  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.agent_knowledge import AgentKnowledgeEntry  # noqa: E402
from backend.models.booking import Booking, BookingResource  # noqa: E402
from backend.models.team import TeamMember  # noqa: E402
from backend.core.security import create_jwt_token, hash_password  # noqa: E402
from backend.services import booking_alerts, booking_service as bs  # noqa: E402

for fn in ("ensure_wallet_columns", "ensure_plan_catalog", "ensure_user_profile_columns", "ensure_chat_v2_columns",
           "ensure_branding_columns", "ensure_knowledge_v2_tables", "ensure_booking_tables", "ensure_team_tables",
           "ensure_finance_tables"):
    getattr(app_module, fn)()
booking_alerts.install()

SENT = []
booking_alerts.SENDER = lambda owner_id, member_id, title, body, url, tag: SENT.append(
    (str(member_id) if member_id else "owner", title, body, url)) or 1
MAILS = []
from backend.services.email_service import EmailService  # noqa: E402
EmailService._send_email_smtp = classmethod(lambda cls, to, subj, html: MAILS.append((to, subj, html)) or True)

cl = TestClient(app_module.app, raise_server_exceptions=False)
db = SessionLocal()
now = datetime.now(timezone.utc)
pro = db.query(SubscriptionPlan).filter(SubscriptionPlan.code == "beauty_pro").first()
owner = User(email="owner@spa.kg", password_hash=hash_password("Passw0rd!"), email_verified=True, is_active=True,
             wallet_balance=0, first_name="Айгерим", company_name="Тай Сабай", business_niche="massage_spa",
             business_profile={"modules": {"booking": True}}, phone="+996700000001")
owner.subscription_plan_id = pro.id
owner.subscription_start_date = now - timedelta(days=2)
owner.subscription_end_date = now + timedelta(days=60)
owner.is_trial = False
db.add(owner)
db.flush()
agent = AgentConfig(user_id=owner.id, name="Администратор")
db.add(agent)
db.flush()
svc = AgentKnowledgeEntry(user_id=owner.id, agent_config_id=agent.id, kind="product", title="Тайский массаж",
                          price=2500, duration_min=60, is_active=True)
db.add(svc)
db.commit()
OWNER = owner.id
HO = {"Authorization": f"Bearer {create_jwt_token(owner.id)}"}
HI = {"Authorization": f"Bearer {create_jwt_token(owner.id, extra={'imp': str(uuid.uuid4())})}"}


def J(r):
    try:
        return r.json()
    except Exception:
        return {}


def msg(r):
    d = J(r)
    x = d.get("detail") or d.get("message")
    return (x.get("message") if isinstance(x, dict) else x) or ""


ov = J(cl.get("/api/booking/overview", headers=HO))
m1 = ov["resources"][0]
cl.patch(f"/api/booking/resources/{m1['id']}", headers=HO, json={"name": "Нурмайрам"})
m2 = J(cl.post("/api/booking/resources", headers=HO, json={"name": "Мастер 2", "role": "Массажист"}))["resource"]
m3 = J(cl.post("/api/booking/resources", headers=HO, json={"name": "Мастер 3", "role": "Массажист"}))["resource"]

# — вход из карточки мастера: имя из черновика («Нурсултан», ещё не сохранено) —
r = cl.post(f"/api/booking/resources/{m2['id']}/login", headers=HI, json={"email": "nurs@spa.kg", "password": "master1",
                                                                         "name": "Нурсултан"})
check("вход поддержки в Beauty-салон: вход мастеру создаётся (место в тарифе)", r.status_code == 200, r.text[:200])
check("вход мастера назван именем из черновика", J(r).get("member", {}).get("name") == "Нурсултан", J(r).get("member"))
nurs_id = J(r)["member"]["id"]
check("пароль вернулся для окна", J(r).get("password") == "master1")
cl.patch(f"/api/booking/resources/{m2['id']}", headers=HO, json={"name": "Нурсултан"})   # «Сохранить» карточки
db.expire_all()
check("сохранили имя мастера — вход остался «Нурсултан»", db.get(TeamMember, uuid.UUID(nurs_id)).name == "Нурсултан")

# — старый вход «Мастер 3» и переименование мастера —
r = cl.post(f"/api/booking/resources/{m3['id']}/login", headers=HO, json={"email": "m3@spa.kg"})
m3_member = J(r)["member"]["id"]
check("вход без имени — имя мастера («Мастер 3»)", J(r)["member"]["name"] == "Мастер 3")
cl.patch(f"/api/booking/resources/{m3['id']}", headers=HO, json={"name": "Алина"})
db.expire_all()
check("переименовали мастера — вход тоже «Алина»", db.get(TeamMember, uuid.UUID(m3_member)).name == "Алина")

# — починка при старте: «Мастер 2» у привязанного входа —
with engine.begin() as conn:
    conn.execute(text("UPDATE team_members SET name = 'Мастер 2' WHERE id = :i"), {"i": nurs_id})
app_module.ensure_team_tables()
db.expire_all()
check("старт: служебное имя входа взято у мастера", db.get(TeamMember, uuid.UUID(nurs_id)).name == "Нурсултан")

# — «Сотрудники»: мастера и связка —
t = J(cl.get("/api/team", headers=HO))
by = {m["id"]: m for m in t["members"]}
check("«Сотрудники»: у входа виден мастер журнала", by[nurs_id]["master"] and by[nurs_id]["master"]["name"] == "Нурсултан",
      by[nurs_id].get("master"))
check("«Сотрудники»: список мастеров для выбора", {x["name"] for x in t["masters"]} >= {"Нурмайрам", "Нурсултан", "Алина"}
      and t["booking_on"] is True)

# — новый сотрудник сразу с мастером + письмо —
r = cl.post("/api/team", headers=HI, json={"name": "Мастер", "email": "nurm@spa.kg", "permissions": ["booking_own"],
                                           "master_id": m1["id"], "send_email": True})
check("поддержка добавляет сотрудника в Beauty-салон", r.status_code == 200, r.text[:200])
nurm = J(r)["member"]
check("новый вход привязан, служебное имя → «Нурмайрам»", nurm["master"] and nurm["master"]["name"] == "Нурмайрам"
      and nurm["name"] == "Нурмайрам", nurm)
check("письмо со входом ушло", J(r).get("email", {}).get("sent") is True and MAILS and MAILS[-1][0] == "nurm@spa.kg"
      and J(r)["password"] in MAILS[-1][2])
r = cl.post("/api/team", headers=HO, json={"name": "Х", "email": "x@spa.kg", "permissions": ["booking_own"],
                                           "master_id": str(uuid.uuid4())})
check("чужой/несуществующий мастер — отказ до создания", r.status_code == 404
      and not db.query(TeamMember).filter(TeamMember.email == "x@spa.kg").first())

# — один вход — один мастер: перепривязка —
r = cl.patch(f"/api/team/{nurm['id']}", headers=HO, json={"master_id": m3["id"], "name": "Нурмайрам"})
db.expire_all()
check("перепривязка: Алина теперь у этого входа, у прежнего — нет",
      str(db.get(BookingResource, uuid.UUID(m3["id"])).team_member_id) == nurm["id"]
      and db.get(BookingResource, uuid.UUID(m1["id"])).team_member_id is None, r.text[:150])
r = cl.patch(f"/api/team/{nurm['id']}", headers=HO, json={"master_id": m1["id"]})
r2 = cl.patch(f"/api/team/{m3_member}", headers=HO, json={"master_id": m3["id"]})
check("вернули привязки", r.status_code == 200 and r2.status_code == 200)
r = cl.patch(f"/api/team/{nurm['id']}", headers=HO, json={"name": "Нурмайрам А."})
db.expire_all()
check("правка без master_id привязку не трогает", str(db.get(BookingResource, uuid.UUID(m1["id"])).team_member_id) == nurm["id"])

# — пароль —
r = cl.post(f"/api/team/{nurs_id}/password", headers=HI, json={"password": "massage77", "send_email": True})
check("свой пароль: задан, письмо ушло", r.status_code == 200 and J(r)["password"] == "massage77"
      and J(r)["email"]["sent"] is True)
r = cl.post("/api/auth/login", json={"email": "nurs@spa.kg", "password": "massage77"})
check("мастер входит с новым паролем → «Мой день»", r.status_code == 200 and "master.html" in (J(r).get("redirect_to") or ""),
      r.text[:200])
HM = {"Authorization": f"Bearer {J(r).get('access_token') or J(r).get('token')}"}
r = cl.post(f"/api/team/{nurs_id}/send-access", headers=HO, json={"password": "master1"})
check("письмо со старым паролем — отказ (пароль сверяется)", r.status_code == 409)
r = cl.post(f"/api/team/{nurs_id}/password", headers=HO, json={"password": "123"})
check("короткий пароль — отказ", r.status_code == 400)

# — кабинет мастера: команда —
day = (bs.to_local(bs.now_utc()).date() + timedelta(days=1))
start = datetime.combine(day, datetime.min.time()).replace(hour=11, tzinfo=bs.BISHKEK)
SENT.clear()
for rid, hh in ((m2["id"], 11), (m2["id"], 14), (m3["id"], 12)):
    rr = cl.post("/api/booking/bookings", headers=HO, json={"service_id": str(svc.id), "resource_id": rid,
                                                            "start": start.replace(hour=hh).isoformat(),
                                                            "client_name": "Айгуль", "client_phone": "+996700111222"})
    assert rr.status_code == 200, rr.text
cl.post("/api/booking/blocks", headers=HO, json={"resource_id": m1["id"], "kind": "vacation",
                                                 "start": start.replace(hour=0).isoformat(),
                                                 "end": (start + timedelta(days=2)).replace(hour=0).isoformat()})
r = cl.get(f"/api/booking/me/team?date={day.isoformat()}&days=3", headers=HM)
tm = J(r)
check("команда: открылась мастеру", r.status_code == 200, r.text[:200])
d0 = tm["days"][0]["masters"] if r.status_code == 200 else []
row = {x["name"]: x for x in d0}
check("команда: я, часы и число записей", row.get("Нурсултан", {}).get("me") is True and row["Нурсултан"]["bookings"] == 2
      and row["Нурсултан"]["hours"], row.get("Нурсултан"))
check("команда: у коллеги в отпуске — «отпуск»", row.get("Нурмайрам", {}).get("away") == "отпуск", row.get("Нурмайрам"))
check("команда: о клиентах коллег — ни слова", "Айгуль" not in r.text and "+996700111222" not in r.text)
check("команда: свой график на неделю и администрация (владелец с телефоном)",
      len(tm.get("my_week") or []) == 7 and tm["contacts"][0]["role"] == "Владелец" and tm["contacts"][0]["phone"])
check("команда: чужой мастер по resource_id мастеру не открывается",
      J(cl.get(f"/api/booking/me/team?resource_id={m3['id']}", headers=HM)).get("days", [{}])[0].get("masters")
      and all(x["me"] == (x["name"] == "Нурсултан") for x in J(cl.get(f"/api/booking/me/team?resource_id={m3['id']}", headers=HM))["days"][0]["masters"]))
check("мастеру закрыто: касса, журнал салона, сотрудники",
      all(cl.get(p, headers=HM).status_code == 403 for p in ("/api/cash/state", "/api/booking/overview", "/api/team",
                                                              "/api/wallet/balance", "/api/finance/summary")))

# — push: подписка сотрудника —
SUB = {"endpoint": "https://push.example.com/abc", "keys": {"p256dh": "BPx", "auth": "au"}}
r = cl.post("/api/push/subscribe", headers=HM, json={"subscription": SUB})
check("мастер включил уведомления", r.status_code == 200 and J(r)["devices"] == 1, r.text[:150])
with engine.connect() as conn:
    mid = conn.execute(text("SELECT team_member_id FROM push_subscriptions WHERE endpoint = :e"), {"e": SUB["endpoint"]}).scalar()
check("подписка помнит сотрудника", str(mid) == nurs_id)
from backend.services import push_service  # noqa: E402
check("телефон мастера — не устройство владельца", push_service.count(db, OWNER) == 0 and push_service.count(db, OWNER, nurs_id) == 1)


# — уведомления о записях —
def wait_sent(n, timeout=5.0):
    t0 = time.time()
    while len(SENT) < n and time.time() - t0 < timeout:
        time.sleep(0.05)
    time.sleep(0.2)


admin = J(cl.post("/api/team", headers=HO, json={"name": "Асель", "email": "asel@spa.kg", "phone": "+996555000111",
                                                  "permissions": ["booking", "inbox"]}))["member"]
check("администратор в «Администрации» мастера",
      any(c["name"] == "Асель" and c["phone"] for c in J(cl.get("/api/booking/me/team", headers=HM))["contacts"]))
wait_sent(3, 2)
check("записал владелец: мастеру — да, владельцу — нет", any(s[0] == nurs_id and "Новая запись к вам" in s[1] for s in SENT)
      and not any(s[0] == "owner" for s in SENT), SENT)
SENT.clear()
# бот (фоновая сессия без «кто»)
s2 = SessionLocal()
u2 = s2.get(User, OWNER)
b = bs.create_booking(s2, u2, start=start.replace(hour=16).isoformat(), service_id=str(svc.id), resource_id=m2["id"],
                      client_name="Бот-клиент", client_phone="+996700999888", source="bot")
s2.commit()
bid = b.id
s2.close()
wait_sent(3)
who = sorted(s[0] for s in SENT)
check("запись от бота: мастеру, администратору и владельцу", who == sorted([nurs_id, admin["id"], "owner"]), SENT)
check("мастеру: без телефона клиента, ссылка на «Мой день»",
      all("+996700999888" not in s[2] for s in SENT if s[0] == nurs_id)
      and all(s[3] == "/static/master.html" for s in SENT if s[0] == nurs_id))
check("владельцу: ссылка открывает запись в журнале", any(s[0] == "owner" and f"open={bid}" in s[3] for s in SENT))
SENT.clear()
# отмена
r = cl.patch(f"/api/booking/bookings/{bid}", headers=HO, json={"status": "cancelled"})
wait_sent(1)
check("отмена — мастеру «Запись отменена»", any(s[0] == nurs_id and "отменена" in s[1] for s in SENT)
      and not any(s[0] == "owner" for s in SENT), (r.status_code, SENT))
SENT.clear()
# мастер записал сам себе
r = cl.get(f"/api/booking/me/slots?service_id={svc.id}&date={day.isoformat()}", headers=HM)
slots = [x for d in J(r).get("days", [{"slots": J(r).get("slots", [])}]) for x in d.get("slots", [])] if r.status_code == 200 else []
st0 = (slots[0]["start"] if slots and isinstance(slots[0], dict) else (slots[0] if slots else start.replace(hour=17).isoformat()))
r = cl.post("/api/booking/me/bookings", headers=HM, json={"service_id": str(svc.id), "start": st0, "client_name": "Свой"})
wait_sent(2)
check("мастер записал сам: его не будим, администратору и владельцу — да",
      r.status_code == 200 and not any(s[0] == nurs_id for s in SENT)
      and {s[0] for s in SENT} == {admin["id"], "owner"}, (r.status_code, r.text[:120], SENT))
SENT.clear()
# пробная запись бота в два шага (savepoint → откат) — никому
s3 = SessionLocal()
u3 = s3.get(User, OWNER)
sp = s3.begin_nested()
bs.create_booking(s3, u3, start=start.replace(hour=18).isoformat(), service_id=str(svc.id), resource_id=m2["id"],
                  client_name="Пробная", client_phone="+996700777666", source="bot")
s3.flush()
sp.rollback()
s3.commit()
s3.close()
time.sleep(0.6)
check("откатанная пробная запись — без уведомлений", not SENT, SENT)

# — мастер не записывает сам —
cl.put("/api/booking/settings", headers=HO, json={"settings": {"master_can_book": False}})
r = cl.post("/api/booking/me/bookings", headers=HM, json={"service_id": str(svc.id), "start": st0, "client_name": "Ещё"})
check("«Мастер сам записывает» выключено — 403", r.status_code == 403, r.text[:150])
check("кабинет мастера знает, что записывать нельзя", J(cl.get("/api/booking/me", headers=HM)).get("can_book") is False)

# — платный тариф: поддержка не тратит деньги клиента —
start_plan = db.query(SubscriptionPlan).filter(SubscriptionPlan.code == "start").first()
if start_plan is None:
    start_plan = SubscriptionPlan(code="start", name="Старт", price=4000, max_assistants=3, description="s", is_active=True)
    db.add(start_plan)
    db.flush()
o2 = User(email="shop@x.kg", password_hash=hash_password("Passw0rd!"), email_verified=True, is_active=True,
          wallet_balance=100000, first_name="Магазин", business_niche="clothing")
o2.subscription_plan_id = start_plan.id
o2.subscription_end_date = now + timedelta(days=20)
db.add(o2)
db.commit()
HI2 = {"Authorization": f"Bearer {create_jwt_token(o2.id, extra={'imp': str(uuid.uuid4())})}"}
r = cl.post("/api/team", headers=HI2, json={"name": "Продавец", "email": "seller@x.kg", "permissions": ["inbox"]})
check("платное место: вход поддержки — 403 (деньги клиента не тратим)", r.status_code == 403, r.text[:150])

print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
