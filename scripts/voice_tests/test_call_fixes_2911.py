"""Звонки салона 29.11.2026 (e5e932f4, 65a745fc, 656a0058): что исправлено.

Часть 1 (без базы):
- «ближайшее время» — это сегодня, а не ошибка «Неверная дата»;
- пожелание по времени словами: «в 2:30» (= 14:30), «после 18», «вечером», «утром до 11»;
- голос: о себе — в роде голоса, о собеседнике — в его роде, без поправок вслух; имя другого рода — не своё;
- режим коротких ответов не объявляется вслух; при конце баланса — инструкция вежливо закончить;
- cedar — голос по умолчанию; звонок начинаем, только если денег хватит хотя бы на минуту.

Часть 2 (PostgreSQL, CALL_FIXES_TEST_DATABASE_URL; база БУДЕТ ОЧИЩЕНА):
- «лимфодренажный массаж и фито-бочка» одной строкой — это визит из двух услуг, а не фито-бочка;
- «а в 14:30 есть?» — да/нет и ближайшее к 14:30, а не те же утренние окна;
- book_appointment с двумя услугами — один визит (общий visit_id);
- «Записи клиента впереди» и client_bookings видят запись по номеру, даже в чужой карточке;
- кошелёк: на звонок нужно хотя бы минута разговора.
"""
import asyncio
import os
import sys
from datetime import date, datetime, time, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("CALL_FIXES_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "postgresql://u:p@localhost/none",
                  PRODUCTION="true", OPENAI_API_KEY="k", JWT_SECRET_KEY="call-fixes-test-secret-0123456789abcdef")
os.environ.pop("LIVE_DEFAULT_VOICE", None)
import logging  # noqa: E402
logging.disable(logging.CRITICAL if not os.environ.get("TEST_LOGS") else logging.NOTSET)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from backend.services import booking_service as bs  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# ───────────────────────────── часть 1 ─────────────────────────────
today = bs.to_local(bs.now_utc()).date()
for w in ("ближайшее время", "ближайшие дни", "азыр", "любой день"):
    try:
        check(f"дата «{w}» — сегодня", bs.parse_day(w) == today)
    except bs.BookingError as e:
        check(f"дата «{w}» — сегодня", False, str(e))

W = bs.parse_time_wish
check("«А в 2:30 есть свободное окошко» → 14:30", (W("А в 2:30 есть свободное окошко") or {}).get("exact") == 14 * 60 + 30)
check("«14:30» → 14:30", (W("14:30") or {}).get("exact") == 870)
check("«после 18» → с 18:00", (W("после 18") or {}).get("start") == 18 * 60 and W("после 18")["exact"] is None)
check("«вечером» → 17:00–24:00", (W("вечером") or {}).get("start") == 17 * 60)
check("«утром до 11» → 06:00–11:00", (W("утром до 11") or {}).get("end") == 11 * 60
      and W("утром до 11")["start"] == 6 * 60)
check("«кечинде» (кыргызский) → вечер", (W("кечинде") or {}).get("start") == 17 * 60)
check("«с 15 до 17» → окно", (W("с 15 до 17") or {}) == {"exact": None, "start": 900, "end": 1020})
check("пусто / «завтра» — без пожелания", W("") is None and W("завтра") is None)
check("«есть 14» не путает «с» внутри слова", (W("есть 14") or {}).get("start") in (None, 0))

from backend.websockets import live_client as lc  # noqa: E402
m = lc.voice_gender_hint("cedar")
check("cedar: о себе в мужском роде", "мужской" in m and "мужском роде" in m)
check("о собеседнике — в его роде, без поправок вслух", "О собеседнике" in m and "не поправляй себя вслух" in m)
check("женское имя на мужском голосе — не своё", "женское имя" in m)
check("marin: женский род, мужское имя — не своё", "мужское имя" in lc.voice_gender_hint("marin"))
check("cedar — голос по умолчанию", lc.LIVE_DEFAULT_VOICE == "cedar")

from backend.websockets import handler_live as hl  # noqa: E402
check("короткие ответы не объявляются вслух", "Never announce" in hl.BREVITY_HINT)
check("конец баланса: закончить вежливо, без слов про деньги",
      "goodbye" in hl.WALLET_WRAP_UP_HINT and "do not mention money" in hl.WALLET_WRAP_UP_HINT)
check("LiveVoiceSession.wrap_up_for_wallet есть", hasattr(hl.LiveVoiceSession, "wrap_up_for_wallet"))
from backend.websockets import wallet_meter as wm  # noqa: E402
check("сторож кошелька предупреждает заранее", wm.WRAP_UP_SEC >= 30 and hasattr(wm.WalletMeter(None, "gpt_live", "a", True), "on_low"))
src = open(os.path.join(ROOT, "backend/websockets/handler_eleven.py"), encoding="utf-8").read()
check("GPT-Live на телефоне подключает предупреждение кошелька", "meter.on_low = session.wrap_up_for_wallet" in src)
from backend.services import wallet_service as ws  # noqa: E402
check("звонок — хотя бы минута разговора", ws.CALL_MIN_SECONDS >= 60)

from backend.functions.registry import discover_functions, registry  # noqa: E402
discover_functions()
fs = registry.get_function("find_booking_slots").get_parameters()["properties"]
ba = registry.get_function("book_appointment").get_parameters()["properties"]
check("find_booking_slots: services и time", "services" in fs and "time" in fs)
check("book_appointment: services", "services" in ba)
cb = registry.get_function("client_bookings").get_description()
check("client_bookings: «передумал» → спросить, отменить или заменить", "передумал" in cb and "отменить" in cb)

if not PG:
    print("SKIP часть 2: CALL_FIXES_TEST_DATABASE_URL не задан")
    print(f"ПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

# ───────────────────────────── часть 2 ─────────────────────────────
from sqlalchemy import text  # noqa: E402
from backend.db.session import engine, SessionLocal  # noqa: E402
from backend.models.base import Base  # noqa: E402
import backend.models  # noqa: E402,F401
from backend.models.user import User  # noqa: E402
from backend.models.subscription import SubscriptionPlan  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.agent_contact import AgentContact  # noqa: E402
from backend.models.booking import Booking, BookingResource  # noqa: E402
from backend.models.sip_gateway import SipCall  # noqa: E402
from backend.services import beauty_services  # noqa: E402
from backend.services.sip_gateway_service import SipGatewayService  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
import app as app_module  # noqa: E402
app_module.ensure_booking_tables()
app_module.ensure_user_profile_columns()
app_module.ensure_wallet_columns()
B = bs.BISHKEK
db = SessionLocal()
NOW = bs.now_utc()
TOMORROW = bs.to_local(NOW).date() + timedelta(days=1)


def at(day: date, hm: str):
    return datetime.combine(day, time.fromisoformat(hm), B).astimezone(timezone.utc)


def hm(iso) -> str:
    return bs.to_local(bs.parse_start(iso)).strftime("%H:%M")


plan = SubscriptionPlan(code="beauty_pro", name="Beauty Pro", price=5990, max_assistants=10, description="p",
                        is_active=True, product="beauty", limits={"staff": 20, "agent_mode": "full"})
db.add(plan)
db.flush()
u = User(email="cf@kg.kg", password_hash="x", email_verified=True, first_name="Айгерим", company_name="Тай Сабай",
         subscription_plan_id=plan.id, subscription_end_date=NOW + timedelta(days=20), business_niche="massage_spa",
         business_profile={"answers": {}})
db.add(u)
db.flush()
first_agent = AgentConfig(user_id=u.id, name="Первый агент", is_active=True)
db.add(first_agent)
db.flush()
call_agent = AgentConfig(user_id=u.id, name="Айгерим Voice", is_active=True)
db.add(call_agent)
db.commit()
user = db.query(User).get(u.id)
page = bs.get_page(db, user, create=True)
page.enabled = True
page.settings = dict(page.settings or {}, title="Тай Сабай", lead_min=0, step_min=30)
db.commit()
lymph = beauty_services.save(db, user, None, {"title": "Лимфодренажный массаж", "price": 3000, "duration_min": 60,
                                              "category": "Массаж"})
barrel = beauty_services.save(db, user, None, {"title": "Фито-бочка", "price": 1000, "duration_min": 20, "category": "СПА"})
db.commit()
week = {dd: [["09:00", "19:00"]] for dd in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
m1 = BookingResource(user_id=u.id, name="Нурсултан", schedule=week, is_active=True)
db.add(m1)
db.commit()

call = SipCall(direction="inbound", status="answered", user_id=u.id, caller="996702699777", did="996556873005")
db.add(call)
db.commit()


class Sock:
    def __init__(self, call_id):
        self.call_id = str(call_id)
        self.transcript = None


CTX = {"assistant_config": call_agent, "websocket": Sock(call.id)}


def run(name, args):
    return asyncio.run(registry.get_function(name).execute(args, CTX))


r = run("find_booking_slots", {"service": "лимфодренажный массаж и фито-бочка", "date": "завтра"})
check("«массаж и фито-бочка» одной строкой — визит из двух услуг", r.get("ok") and r.get("visit")
      and [s["title"] for s in r.get("services", [])] == ["Лимфодренажный массаж", "Фито-бочка"], r)
check("визит: сумма обеих услуг и «до скольки»", r.get("total_price") == 4000.0
      and r["slots"] and "(до " in r["slots"][0]["say"], r.get("slots"))

r = run("find_booking_slots", {"service": "лимфодренажный массаж", "date": "ближайшее время"})
check("«ближайшее время» — окна, а не ошибка даты", r.get("ok") and r.get("slots"), r)

r = run("find_booking_slots", {"service": "лимфодренажный массаж", "date": "завтра", "time": "А в 2:30 есть?"})
check("«в 2:30» завтра свободно — окно 14:30 и «свободно»", r.get("ok") and r["slots"]
      and hm(r["slots"][0]["start"]) == "14:30" and "свободно" in (r.get("note") or ""), r)

blocker = Booking(user_id=u.id, resource_id=m1.id, service_entry_id=lymph.id, service_title="Лимфодренажный массаж",
                  client_name="Другой", client_phone="+996700000001", start_at=at(TOMORROW, "14:00"),
                  end_at=at(TOMORROW, "15:30"), status="booked", price=3000, source="owner")
db.add(blocker)
db.commit()
r = run("find_booking_slots", {"service": "лимфодренажный массаж", "date": "завтра", "time": "14:30"})
times = [hm(s["start"]) for s in r.get("slots", [])]
check("14:30 занято — «нет» и ближайшие к 14:30, а не утро", r.get("ok") and "нет" in (r.get("note") or "")
      and times and "09:00" not in times and all(abs(int(t[:2]) - 14) <= 3 for t in times), (times, r.get("note")))

r = run("find_booking_slots", {"service": "лимфодренажный массаж", "date": "завтра", "time": "после 17"})
check("«после 17» — только с 17:00", r.get("ok") and r["slots"]
      and all(hm(s["start"]) >= "17:00" for s in r["slots"]), [hm(s["start"]) for s in r.get("slots", [])])

start = at(TOMORROW, "10:00").isoformat()
r = run("book_appointment", {"start": start, "services": ["лимфодренажный массаж", "фито-бочка"], "client_name": "Дарыя"})
db.expire_all()
rows = db.query(Booking).filter(Booking.client_phone == "+996702699777").order_by(Booking.start_at).all()
check("book_appointment с двумя услугами — один визит", r.get("ok") and len(rows) == 2 and rows[0].visit_id
      and rows[0].visit_id == rows[1].visit_id and [x.service_title for x in rows] == ["Лимфодренажный массаж", "Фито-бочка"],
      (r, [(x.service_title, x.visit_id) for x in rows]))
check("в ответе обе услуги", "Фито-бочка" in (r.get("say") or ""), r.get("say"))

# Запись лежит в карточке первого агента, а звонит клиентка, узнанная агентом звонка, — та же по номеру.
card_call = AgentContact(user_id=u.id, agent_config_id=call_agent.id, name="Дарыя 2", phone="+996702699777",
                         status="active", memory={})
db.add(card_call)
db.commit()
line = SipGatewayService.contact_bookings_line(db, card_call)
check("«Записи клиента впереди» — по номеру, даже из чужой карточки", "Лимфодренажный массаж" in line, line)
r = run("client_bookings", {})
check("client_bookings находит запись по номеру", r.get("ok") and r.get("bookings"), r)

from backend.services.wallet_service import WalletService  # noqa: E402
user.wallet_balance = 300            # 3 сома — меньше минуты разговора
db.commit()
check("кошелёк на 3 сома: на звонок не хватает", not WalletService.can_start_call(db, u.id, ws.CALL_MIN_SECONDS)
      and WalletService.can_start_call(db, u.id))
user.wallet_balance = 100_00
db.commit()
check("кошелёк на 100 сом: можно звонить", WalletService.can_start_call(db, u.id, ws.CALL_MIN_SECONDS))

db.close()
print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
