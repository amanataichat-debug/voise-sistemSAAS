"""Салоны (Voksy Beauty) — переписка как у администратора, группа на одно время, предоплата по чеку (01.12.2026).

Владелица Тай Сабай: «ответы сухие; список услуг одним предложением; ознакомление странное», гости приходят
по 2–3 человека, предоплата 500 сом по QR, чек сверяет код (получатель «Нурмайрам Т.Т», 0556 873 005).

Часть 1 — без базы: оформление текста, сверка чека, правила переписки.
Часть 2 — PostgreSQL при BEAUTY_CHAT_TEST_DATABASE_URL: группа из трёх, итог со значками, QR из файлов,
проверка чека → касса и «подтвердил», повтор чека, чужой получатель.
"""
import asyncio
import json
import os
import sys
from datetime import date, datetime, time, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
os.environ.setdefault("JWT_SECRET_KEY", "beauty-chat-test-secret-0123456789abcdef")
os.environ.setdefault("OPENAI_API_KEY", "k")
os.environ.setdefault("HOST_URL", "https://t.voksyai.online")
PG = os.environ.get("BEAUTY_CHAT_TEST_DATABASE_URL")
if PG:
    os.environ["DATABASE_URL"] = PG
    os.environ["PRODUCTION"] = "true"
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# ───────────────────────────── часть 1 ─────────────────────────────
import importlib.util  # noqa: E402


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, path))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


ms = _load("ms", "backend/services/message_style.py")
pr = _load("pr", "backend/services/prepay_receipt.py")

text_ = ("Здравствуйте! Салон Тай Сабай 🌿\n\nУ нас есть:\n1) Тайский массаж — 60 мин — 1 500 сом\n"
         "2) Классический — 60 мин — 1 200 сом\n- СПА «Релакс» — 90 мин — 2 500 сом 😊\n\n"
         "📅 Когда: Среда, 2 декабря, 18:00\n📍 Адрес: Чуйкова 132В\nНа какой день удобно? 🙏 💆 ✨ 🔥")
rich = ms.clean_client_text(text_, rich=True)
plain = ms.clean_client_text(text_)
check("салон: нумерация «1)» остаётся", "1) Тайский массаж: 60 мин, 1 500 сом" in rich, rich)
check("салон: маркер «-» → «• »", "• СПА Релакс: 90 мин, 2 500 сом" in rich, rich)
check("салон: значки строк итога остаются", "📅 Когда" in rich and "📍 Адрес" in rich, rich)
check("салон: внутри текста не больше 3 смайликов", sum(rich.count(e) for e in "🌿😊🙏💆✨🔥") <= 3 + 0, rich)
check("салон: абзацы сохраняются", "\n\n" in rich)
check("не салон: как раньше — без списков и одним смайликом", "1)" not in plain and plain.count("🌿") == 1
      and "📅" not in plain and "😊" not in plain, plain)
check("не салон: строки без ведущих пробелов", all(not l.startswith(" ") for l in plain.split("\n")), plain)

today = date(2026, 12, 1)
kw = dict(recipient_name="Нурмайрам Т.Т", recipient_phone="0556 873 005", amount_due=500, today=today)
mbank = ("Перевод выполнен\nПолучатель: Нурмайрам Т.\nНомер: +996 556 ***005\nСумма: 500,00 сом\n"
         "Дата: 01.12.2026 14:05\nНомер операции: 7731928840")
r = pr.check_text(mbank, **kw)
check("чек Mbank: имя и скрытый номер совпали, сумма, дата → ok", r["ok"] and r["name"] and r["phone"], r)
r = pr.check_text("Получатель: Nurmairam T.\nСумма 500 KGS\n30.11.2026", **kw)
check("имя латиницей тоже узнаём", r["ok"] and r["name"], r)
r = pr.check_text("Перевод на +996556873005\nИтого 500 с", **kw)
check("только номер полностью — ok", r["ok"] and r["phone"], r)
r = pr.check_text("Получатель: Айбек К.\nНомер: +996 700 ***123\nСумма: 500 сом\n01.12.2026", **kw)
check("чужой получатель → не ok, причина про получателя", not r["ok"] and "получател" in " ".join(r["problems"]), r)
r = pr.check_text("Получатель: Нурмайрам Т.\nСумма: 300 сом\n01.12.2026", **kw)
check("сумма меньше предоплаты → не ok", not r["ok"] and "300" in " ".join(r["problems"]), r)
r = pr.check_text("Получатель: Нурмайрам Т.\nСумма: 500 сом\n20.11.2026", **kw)
check("старый чек → не ok", not r["ok"] and "старше" in " ".join(r["problems"]), r)
r = pr.check_text("Получатель: Нурмайрам Т.\n+996 *** *** ***\nСумма: 500 сом", **kw)
check("номер целиком скрыт — не считается совпадением номера", not r["phone"] and r["ok"], r)
check("номер операции → отпечаток чека", pr.fingerprint(mbank) == "txn:7731928840", pr.fingerprint(mbank))
check("без номера операции — отпечаток текста, одинаковый для одного текста",
      pr.fingerprint("Сумма 500 сом") == pr.fingerprint("сумма  500 СОМ") and pr.fingerprint("x").startswith("txt:"))
check("дата «1 декабря» понимается", date(2026, 12, 1) in pr.receipt_dates("Платёж 1 декабря 14:05", today))

src_orch = open(os.path.join(ROOT, "backend/services/agent_orchestrator.py"), encoding="utf-8").read()
cc = _load("cc", "backend/services/chat_conscience.py")
for frag in ("   - КОРОТКО: 1–3 короткие строки. Не объясняй всё текстом, не перечисляй\\n",
             "   - Новому клиенту представься одной короткой строкой (имя, компания), без «я ИИ-ассистент».\\n"):
    check("салону снимается: " + frag.strip()[:40], src_orch.count(frag) >= 2, frag)
for frag in ("   - Длина и тон — как у собеседника: коротко написал — коротко ответь.\n",
             "   - Оформление: без скобок, тире, звёздочек и решёток. Цены и тарифы — столбцом,\n"):
    check("в CHAT_MIND есть то, что салону снимаем: " + frag.strip()[:30], frag in cc.CHAT_MIND)
check("стиль салона: приветствие от салона, полный прайс, язык гостя",
      "от\n     имени салона" in cc.BEAUTY_CHAT_STYLE and "ПОЛНЫЙ список" in cc.BEAUTY_CHAT_STYLE
      and "по-кыргызски" in cc.BEAUTY_CHAT_STYLE)
check("стиль салона нейтрален: нет названия Тай Сабай", "Тай Сабай" not in cc.BEAUTY_CHAT_STYLE)

# 03.12.2026, салон Анэль: ответ про чек ушёл 4 сообщениями, итог записи — двумя («не надо спамить»)
cs = _load("cs", "backend/services/chat_split.py")
long_reply = ("Алина, добрый вечер! 🙏\n\nПосмотрела ваш чек, к сожалению, он не подходит.\n\n"
              "Оплата прошла на Фастфуд Оливье, а нужно на ИП Акелбаева А. М. И сумма 265 сом вместо 300 сом.\n\n"
              "Проверьте, пожалуйста, и пришлите верный чек, я сразу подтвержу запись.")
check("не салон: длинный ответ режется на несколько сообщений (как раньше)", len(cs.split_reply(long_reply)) > 1)
# 03.12.2026, владелец: «короткие сообщения по 5–9 слов, на 2–3 куска, а не одним залпом»
sh = cs.split_reply(long_reply, short=True)
check("салон: длинный ответ — не больше трёх сообщений", 2 <= len(sh) <= 3, sh)
check("салон: «А. М.» не рвёт фразу", any("Акелбаева А. М." in x for x in sh), sh)
sh = cs.split_reply("Здравствуйте! Я Алина, администратор салона Анэль ✨\n---\nНа какую услугу и время вас записать?", short=True)
check("салон: приветствие — короткими фразами, вопрос последним",
      len(sh) == 3 and sh[0] == "Здравствуйте!" and sh[-1].endswith("?"), sh)
sh = cs.split_reply("Маникюр с покрытием стоит 1 200 сом ✨ На какое время вас записать: сегодня или завтра?", short=True)
check("салон: смайлик вместо точки тоже конец фразы", len(sh) == 2 and sh[0].endswith("✨"), sh)
card = "Камила, добрый вечер! Подтверждаю запись:\n---\n💆 Маникюр с покрытием\n📅 Завтра, 13:00\n💰 1 200 сом"
sh = cs.split_reply(card, short=True)
check("салон: итог записи целиком и вместе с «Подтверждаю запись:»",
      len(sh) == 2 and sh[1].startswith("Подтверждаю запись:\n💆") and "1 200 сом" in sh[1] and "---" not in sh[1], sh)
check("салон: короткий ответ — одним сообщением", cs.split_reply("Хорошо, ждём вас 🙏", short=True) == ["Хорошо, ждём вас 🙏"])
check("салон: одинокий смайлик не уходит отдельным сообщением",
      cs.split_reply("Спасибо!\n---\n🙏", short=True) == ["Спасибо! 🙏"])
check("салон: огромный прайс делится по строкам под лимит Telegram",
      all(len(x) <= cs.SINGLE_MAX for x in cs.split_reply("Прайс:\n" + "Строка прайса: 1 000 сом\n" * 400, short=True)))
check("стиль салона: короткие сообщения 5–9 слов, 1–3 сообщения, итог и прайс не делить",
      "5–9 слов" in cc.BEAUTY_CHAT_STYLE and "1–3 коротких сообщения" in cc.BEAUTY_CHAT_STYLE
      and "их не дели" in cc.BEAUTY_CHAT_STYLE and "Одно сообщение за ответ" not in cc.BEAUTY_CHAT_STYLE)

if not PG:
    print("SKIP часть 2: BEAUTY_CHAT_TEST_DATABASE_URL не задан")
    print(f"ПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

# ───────────────────────────── часть 2 ─────────────────────────────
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
from backend.models.agent_file import AgentFile  # noqa: E402
from backend.models.booking import Booking, BookingResource  # noqa: E402
from backend.services import booking_service as bs  # noqa: E402
from backend.services import prepay_receipt  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
import app as app_module  # noqa: E402
app_module.ensure_booking_tables()
app_module.ensure_branding_columns()
app_module.ensure_user_profile_columns()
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
agent = AgentConfig(user_id=u.id, name="Тай Сабай", call_window_enabled=False)
db.add(agent)
db.flush()
combo = AgentKnowledgeEntry(user_id=u.id, agent_config_id=agent.id, kind="product", title="Комбо массаж 4в1", body="",
                            price=1990, duration_min=90, prepay={"type": "fixed", "value": 500})
db.add(combo)
db.commit()
page = bs.get_page(db, u)
page.settings = dict(page.settings or {}, address="Чуйкова 132В", prepay_recipient_name="Нурмайрам Т.Т",
                     prepay_recipient_phone="0556 873 005")
m1 = bs.ensure_resources(db, u)[0]
m1.schedule = {d: [["10:00", "22:00"]] for d in bs.DAYS}
m2 = BookingResource(user_id=u.id, name="Нура", color="#0d9488", position=1, days_off=[],
                     schedule={d: [["10:00", "22:00"]] for d in bs.DAYS})
m3 = BookingResource(user_id=u.id, name="Алина", color="#7c3aed", position=2, days_off=[],
                     schedule={d: [["12:00", "22:00"]] for d in bs.DAYS})
db.add_all([m2, m3])
db.commit()
check("настройки: получатель сохраняется в settings_of", bs.settings_of(page)["prepay_recipient_name"] == "Нурмайрам Т.Т")

qr = AgentFile(user_id=u.id, agent_config_id=agent.id, source="library", kind="image", filename="qr.jpg",
               title="QR-код для предоплаты", status="ready", storage_key="x")
db.add(qr)
client = AgentContact(user_id=u.id, agent_config_id=agent.id, name="Бермет", phone="+996700111222", status="new")
db.add(client)
db.commit()

from backend.services import booking_tools  # noqa: E402
ctx = {"surface": "postcall", "current_contact_id": str(client.id), "user": u, "user_id": str(u.id),
       "agent_config_id": str(agent.id), "call_direction": "whatsapp_inbound"}


def tool(name, args):
    return json.loads(asyncio.run(booking_tools.execute(name, args, ctx, db)))


day = (datetime.now(B) + timedelta(days=2)).date()
out = tool("find_booking_slots", {"service": "комбо", "date": day.isoformat(), "guests": 3, "all_day": True})
times = (out.get("day_list") or "").split("\n")
check("группа из 3: времена только когда свободны три мастера (Алина с 12:00)", out.get("ok") and times
      and times[0] == "12:00" and "10:00" not in times, (times[:4], out.get("note")))
bs.create_booking(db, u, start=datetime.combine(day, time(14, 0), B).isoformat(), resource_id=m2.id,
                  client_name="Занято", source="owner")
db.commit()
out = tool("find_booking_slots", {"service": "комбо", "date": day.isoformat(), "guests": 3, "time": "14:00"})
times = [s["time"] for s in out.get("slots", [])]
days_ = {bs.to_local(bs.parse_start(x["start"])).date() for x in out.get("slots", [])}
check("занят один мастер на 14:00 → в этот день для троих 14:00 нет, рядом 15:00",
      "14:00" not in times and "15:00" in times and days_ == {day}, (times, days_))

start = datetime.combine(day, time(17, 0), B).isoformat()
out = tool("create_booking", {"service": "комбо", "start": start, "guests": 3, "guest_names": ["Бермет", "Айжан"]})
card = out.get("card") or ""
check("группа: итог со значками, гостей 3, × 3, итого и предоплата", out.get("needs_confirmation")
      and "👥 Гостей: 3" in card and "× 3" in card and "💰 Итого: 5 970 сом" in card
      and "💳 Предоплата: 1 500 сом" in card and "📍 Адрес: Чуйкова 132В" in card, card)
check("пробная запись ничего не записала", db.query(Booking).filter(Booking.contact_id == client.id).count() == 0)

from backend.models.agent_whatsapp import AgentWhatsAppMessage  # noqa: E402
now = datetime.utcnow()
db.add_all([
    AgentWhatsAppMessage(agent_config_id=agent.id, agent_contact_id=client.id, direction="outbound", body=card,
                         created_at=now + timedelta(seconds=1)),
    AgentWhatsAppMessage(agent_config_id=agent.id, agent_contact_id=client.id, direction="inbound", body="Да, записывайте",
                         created_at=now + timedelta(seconds=2)),
])
db.commit()
try:
    out = tool("create_booking", {"confirmation_id": out["confirmation_id"]})
except Exception as e:      # noqa: BLE001
    out = {"error": str(e)}
rows = db.query(Booking).filter(Booking.contact_id == client.id).order_by(Booking.client_name).all()
check("после «да» — три записи на одно время, три разных мастера", len(rows) == 3
      and len({r.resource_id for r in rows}) == 3 and len({r.start_at for r in rows}) == 1, (out.get("error"), len(rows)))
check("имена гостей: Бермет, Айжан, третий — «Бермет, гость 3»",
      sorted(r.client_name for r in rows) == ["Айжан", "Бермет", "Бермет, гость 3"], [r.client_name for r in rows])
check("после записи — QR из файлов салона", (out.get("prepay") or {}).get("qr_file_id") == str(qr.id), out.get("prepay"))
check("подпись к QR и есть сообщение о предоплате (без отдельного текста)",
      "отдельным текстом её не повторяй" in ((out.get("prepay") or {}).get("qr_hint") or ""), out.get("prepay"))
# 03.12.2026: запись сделали на звонке — разбор после звонка не знал QR и прислал только текст про предоплату
lst = tool("list_bookings", {})
check("записи клиента, ждущие предоплату, — с QR и суммой за всю группу (разбор после звонка)",
      (lst.get("prepay") or {}).get("qr_file_id") == str(qr.id) and (lst.get("prepay") or {}).get("amount") == 1500
      and all(b.get("prepay_due") == 500 for b in lst.get("bookings") or []), lst)

# чек: чужой получатель
bad = AgentFile(user_id=u.id, agent_config_id=agent.id, source="inbound", kind="image", filename="r1.jpg",
                status="ready", extracted_text="Получатель: Айбек К.\nСумма: 1 500 сом\n" + datetime.now(B).strftime("%d.%m.%Y"))
good_text = ("Перевод выполнен\nПолучатель: Нурмайрам Т.\n+996 556 ***005\nСумма: 1 500,00 сом\n"
             + datetime.now(B).strftime("%d.%m.%Y") + "\nНомер операции: 99887766554")
good = AgentFile(user_id=u.id, agent_config_id=agent.id, source="inbound", kind="image", filename="r2.jpg",
                 status="ready", extracted_text=good_text)
db.add_all([bad, good])
db.commit()
sent = []
prepay_receipt._notify = lambda *a, **k: sent.append(a[-1])
out = tool("check_prepay_receipt", {"file_id": str(bad.id)})
check("чужой получатель → не принят, запись не подтверждена", not out.get("ok") and out.get("problems")
      and all(r.prepaid_at is None for r in rows), out)
check("владельцу — сообщение о непрошедшем чеке", sent and sent[-1], sent)
out = tool("check_prepay_receipt", {"file_id": str(good.id)})
db.expire_all()
rows = db.query(Booking).filter(Booking.contact_id == client.id).all()
check("верный чек → предоплата у всех троих, «подтвердил»", out.get("ok") and all(r.prepaid_at for r in rows)
      and all(r.status == "confirmed" for r in rows), (out, [(r.prepaid_at, r.status) for r in rows]))
lst = tool("list_bookings", {})
check("предоплата получена — list_bookings больше не просит QR", "prepay" not in lst
      and not any("prepay_due" in b for b in lst.get("bookings") or []), lst)
from backend.models.cashbox import CashReceipt  # noqa: E402
recs = db.query(CashReceipt).filter(CashReceipt.user_id == u.id).all()
check("в кассе — чеки предоплаты QR на 1 500", recs and abs(sum(float(r.total) for r in recs) - 1500) < 0.01
      and all(r.prepay for r in recs), [(float(r.total), r.prepay) for r in recs])
out2 = tool("check_prepay_receipt", {"file_id": str(good.id)})
check("тот же чек ещё раз — уже оплачено, второй оплаты нет", out2.get("ok") and out2.get("already")
      and db.query(CashReceipt).filter(CashReceipt.user_id == u.id).count() == len(recs), out2)

# повтор чека для другой записи другого клиента
other = AgentContact(user_id=u.id, agent_config_id=agent.id, name="Мээрим", phone="+996700333444", status="new")
db.add(other)
db.commit()
bs.create_booking(db, u, start=datetime.combine(day, time(19, 0), B).isoformat(), service_id=combo.id,
                  contact_id=other.id, client_name="Мээрим", source="owner")
db.commit()
dup = AgentFile(user_id=u.id, agent_config_id=agent.id, source="inbound", kind="image", filename="r3.jpg",
                status="ready", extracted_text=good_text.replace("1 500,00", "500,00"))
db.add(dup)
db.commit()
ctx2 = dict(ctx, current_contact_id=str(other.id))
out3 = json.loads(asyncio.run(booking_tools.execute("check_prepay_receipt", {"file_id": str(dup.id)}, ctx2, db)))
check("тот же номер операции для другой записи → «уже присылали»", not out3.get("ok")
      and "уже присылали" in " ".join(out3.get("problems") or []), out3)

# одно напоминание на компанию: три записи на одно время у одной карточки → одно сообщение
from backend.services import automations  # noqa: E402
from backend.models.automation import NotificationQueue  # noqa: E402
grp_start = min(r.start_at for r in rows)
n24 = automations.plan_bookings(db, grp_start - timedelta(hours=20))
n2 = automations.plan_bookings(db, grp_start - timedelta(minutes=90))
q = db.query(NotificationQueue).filter(NotificationQueue.contact_id == client.id).all()
by_rule = {}
for it in q:
    by_rule[it.rule] = by_rule.get(it.rule, 0) + 1
check("компания из трёх: одно напоминание накануне и одно в день визита", by_rule.get("reminder_24h") == 1
      and by_rule.get("reminder_2h") == 1, by_rule)
check("повторный план ничего не добавляет", automations.plan_bookings(db, grp_start - timedelta(minutes=80)) == 0)

# ───── 03.12.2026, салон Анэль: QR в «Настройках записи», предоплата всем услугам, QR после звонка ─────
from backend.services import prepay_setup  # noqa: E402
from backend.services import agent_tools as at_mod  # noqa: E402
from backend.models.agent_call import AgentCall  # noqa: E402
plain_qr = AgentFile(user_id=u.id, agent_config_id=agent.id, source="library", kind="image",
                     filename="WhatsApp Image 2026-12-03.jpeg", status="ready", storage_key="y",
                     title=prepay_setup.QR_TITLE)
nail = AgentKnowledgeEntry(user_id=u.id, agent_config_id=agent.id, kind="product", title="Маникюр с покрытием",
                           body="", price=1200, duration_min=90)
qr_item = AgentKnowledgeEntry(user_id=u.id, agent_config_id=agent.id, kind="product", title="QR код", body="")
db.add_all([plain_qr, nail, qr_item])
db.commit()
page = bs.get_page(db, u)
page.settings = dict(page.settings or {}, prepay_qr_file_id=str(plain_qr.id))
db.commit()
check("QR из «Настроек записи» главнее файла с «QR» в названии",
      (booking_tools.prepay_qr_file(db, u.id) or {}).get("file_id") == str(plain_qr.id))
st_ = prepay_setup.status(db, u)
check("статус: QR из настроек, услуга без предоплаты видна, «QR код» в прайсе — предупреждение",
      (st_.get("qr") or {}).get("where") == "settings" and "Маникюр с покрытием" in st_["without_prepay"]
      and [x["title"] for x in st_["qr_in_price"]] == ["QR код"] and st_["services_with_prepay"] == 1, st_)
out = prepay_setup.set_all_services(db, u, 300)
db.expire_all()
nail = db.query(AgentKnowledgeEntry).filter(AgentKnowledgeEntry.id == nail.id).first()
qr_item = db.query(AgentKnowledgeEntry).filter(AgentKnowledgeEntry.id == qr_item.id).first()
check("«Поставить всем услугам»: 300 сом у каждой услуги, позиция «QR код» не тронута",
      nail.prepay == {"type": "fixed", "value": 300.0} and qr_item.prepay is None
      and out["services_with_prepay"] == out["services_total"] == 2, (nail.prepay, qr_item.prepay, out))
try:
    prepay_setup.set_all_services(db, u, "abc")
    check("неверная сумма — понятный отказ", False)
except prepay_setup.PrepayError as e:
    check("неверная сумма — понятный отказ", "цифрами" in str(e), str(e))

# звонок: голосовой агент записал Камилу, после разбора агент QR не отправил — отправляет код
kamila = AgentContact(user_id=u.id, agent_config_id=agent.id, name="Камила", phone="+996707631000", status="new")
db.add(kamila)
db.commit()
call_started = datetime.utcnow() - timedelta(minutes=3)
bk = bs.create_booking(db, u, start=datetime.combine(day + timedelta(days=1), time(13, 0), B).isoformat(),
                       service_id=nail.id, contact_id=kamila.id, client_name="Камила", source="call")
db.commit()
check("запись на маникюр после «всем услугам» — с предоплатой 300", float(bk.prepay_amount or 0) == 300, bk.prepay_amount)
call = AgentCall(agent_contact_id=kamila.id, agent_config_id=agent.id, user_id=u.id, status="completed",
                 direction="inbound", duration_seconds=120)
db.add(call)
db.commit()
sent_files = []


async def _fake_send(args, user_id, agent_config, db_, skip_rate_limit=False):
    sent_files.append(dict(args, skip=skip_rate_limit))
    db_.add(AgentWhatsAppMessage(agent_config_id=agent_config.id, agent_contact_id=args["agent_contact_id"],
                                 direction="outbound", body=args.get("caption") or "", attachment_id=args["file_id"]))
    db_.commit()
    return {"ok": True}


real_send = at_mod.fn_whatsapp_send_file
at_mod.fn_whatsapp_send_file = _fake_send
try:
    asyncio.run(prepay_setup.ensure_qr_after_run(call.id, "inbound", call_started))
    check("после звонка QR ушёл кодом: файл из настроек, «Предоплата 300 сом», без лимита «два подряд»",
          len(sent_files) == 1 and sent_files[0]["file_id"] == str(plain_qr.id)
          and sent_files[0]["caption"].startswith("Предоплата 300 сом") and sent_files[0]["skip"], sent_files)
    asyncio.run(prepay_setup.ensure_qr_after_run(call.id, "inbound", call_started))
    check("QR уже ушёл — второй раз не шлём", len(sent_files) == 1, sent_files)
    # старая запись, не тронутая в этом разборе, QR не вызывает
    old_call = AgentCall(agent_contact_id=other.id, agent_config_id=agent.id, user_id=u.id, status="completed",
                         direction="whatsapp_inbound", duration_seconds=0)
    db.add(old_call)
    db.commit()
    asyncio.run(prepay_setup.ensure_qr_after_run(old_call.id, "whatsapp_inbound", datetime.utcnow()))
    check("переписка без новой записи — QR не шлём", len(sent_files) == 1, sent_files)
finally:
    at_mod.fn_whatsapp_send_file = real_send
check("QR предоплаты в инструменте не держит лимит подряд", at_mod._is_prepay_qr(db, u.id, {"file_id": str(plain_qr.id)})
      and not at_mod._is_prepay_qr(db, u.id, {"file_id": str(qr.id)}))
check("ответ салону короткими фразами (rich_for)", at_mod._short_parts(db, u.id))

db.close()
print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
