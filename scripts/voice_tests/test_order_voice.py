"""Заказ на звонке (05.12.2026, суши-доставка): голосовой агент собирал заказ, а оформить не мог — заказ оставался
в стенограмме. Теперь place_order (functions/order_voice.py) + страховка в разборе звонка.

Часть 1 (без базы): функция зарегистрирована, схема годится для Gemini, включается перед звонком только при
«Заказах» (в памяти, карточка в базе не меняется), идёт в фоновом потоке, разбор звонка знает правило «заказ
со звонка», Telegram владельцу — «Заказ со звонка».

Часть 2 (PostgreSQL, ORDER_VOICE_TEST_DATABASE_URL; база БУДЕТ ОЧИЩЕНА):
- доставка без адреса — «нужен адрес», заказа нет;
- первый вызов — итог с суммой и доставкой (по настройкам заказов), в базе ничего;
- второй с client_agreed, пока клиент не ответил по стенограмме, — отказ; после ответа — заказ оформлен:
  номер, сумма, канал «call», карточка клиента по номеру звонка, способ оплаты, владельцу — сообщение;
- блюда нет в меню / нет в наличии — понятный отказ «уточни»; заказы выключены — «администратор перезвонит»;
- звонок WhatsApp со скрытого номера — просит номер, с номером оформляет (канал wa_call);
- самовывоз — без адреса, без доставки, с адресом самовывоза; тест в браузере — пауза 2 с вместо стенограммы.
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("ORDER_VOICE_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "postgresql://u:p@localhost/none",
                  PRODUCTION="true", OPENAI_API_KEY="k", JWT_SECRET_KEY="order-voice-test-secret-0123456789abcdef")
import logging  # noqa: E402
logging.disable(logging.CRITICAL if not os.environ.get("TEST_LOGS") else logging.NOTSET)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from backend.functions.registry import discover_functions, registry  # noqa: E402
from backend.services import agent_voice_context as avc  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


def src(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


# ───────────────────────────── часть 1 ─────────────────────────────
discover_functions()
fn = registry.get_function("place_order")
check("place_order зарегистрирована", fn is not None)
from backend.websockets.gemini_client import gemini_schema  # noqa: E402
sch = json.dumps(gemini_schema(fn.get_parameters()), ensure_ascii=False)
check("схема для Gemini без examples/default", "examples" not in sch and '"default"' not in sch)
check("схема: позиции, доставка/самовывоз, адрес, оплата, client_agreed",
      all(k in sch for k in ('"items"', '"delivery_type"', '"address"', '"payment_method"', '"client_agreed"')))
desc = fn.get_description()
check("описание: два шага, итог клиенту, не спрашивать номер", "client_agreed" in desc and "итог" in desc
      and "не спрашивай" in desc)
check("описание без нашего бренда", "Voksy" not in desc and "Суши" not in desc)
check("включается перед звонком набором «Заказы»", "place_order" in avc.ORDER_VOICE_FUNCTIONS)
check("звонок и тест агента включают функцию заказа",
      "apply_live_order_functions" in src("backend/api/sip_gateway.py")
      and "apply_live_order_functions" in src("backend/websockets/handler_eleven.py"))
from backend.websockets.function_calls import OFFLOAD_FUNCTIONS  # noqa: E402
check("заказ — в фоновом потоке (запросы к базе не держат звук)", "place_order" in OFFLOAD_FUNCTIONS)
orch = src("backend/services/agent_orchestrator.py")
check("разбор звонка: правило «заказ со звонка» в обоих направлениях",
      "ЗАКАЗ СО ЗВОНКА" in orch and orch.count("+ call_order_rule") == 2)

from backend.models.eleven_assistant import ElevenAssistantConfig  # noqa: E402


class _U:
    business_niche = "sushi"
    business_profile = {"answers": {}}


card = ElevenAssistantConfig(name="t", functions={"enabled_functions": ["hangup_call"]})
avc._apply_live_set(card, avc.ORDER_VOICE_FUNCTIONS, True)
check("в памяти: функция добавлена к карточке", card.functions == {"enabled_functions": ["hangup_call", "place_order"]},
      card.functions)
avc._apply_live_set(card, avc.ORDER_VOICE_FUNCTIONS, False)
check("в памяти: без «Заказов» — снята", card.functions == {"enabled_functions": ["hangup_call"]}, card.functions)
from backend.services import order_service as osvc  # noqa: E402
check("у ниши «Суши и роллы» заказы включены", osvc.orders_enabled(_U()))


class _O:
    number, client_name, client_phone, items, total, delivery_fee = 1001, "Айбек", "+996700", [], 1000, 0
    delivery_type, address, delivery_when, payment_method, paid, note = "pickup", None, None, "qr", False, None
    channel = "call"


check("Telegram владельцу: «Заказ со звонка»", "Заказ со звонка № 1001" in osvc.owner_order_text(_O()))
_O.channel = "whatsapp"
check("заказ из переписки — по-прежнему «Бот оформил заказ»", "Бот оформил заказ № 1001" in osvc.owner_order_text(_O()))

if not PG:
    print("SKIP: часть 2 — ORDER_VOICE_TEST_DATABASE_URL не задан")
    print(f"ПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

# ───────────────────────────── часть 2 ─────────────────────────────
from sqlalchemy import text  # noqa: E402
from backend.db.session import engine, SessionLocal  # noqa: E402
from backend.models.base import Base  # noqa: E402
import backend.models  # noqa: E402,F401
from backend.models.user import User  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.agent_contact import AgentContact  # noqa: E402
from backend.models.agent_knowledge import AgentKnowledgeEntry  # noqa: E402
from backend.models.order import Order  # noqa: E402
from backend.models.sip_gateway import SipCall  # noqa: E402
from backend.services.call_transcript import CallTranscript  # noqa: E402
from backend.functions import order_voice  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
import app as app_module  # noqa: E402
app_module.ensure_user_profile_columns()
app_module.ensure_order_tables()
db = SessionLocal()
now = datetime.now(timezone.utc)

owner = User(email="sushi@test.kg", password_hash="x", email_verified=True, is_active=True, first_name="Нурлан",
             company_name="Суши", business_niche="sushi", business_profile={"answers": {}})
other = User(email="salon@test.kg", password_hash="x", email_verified=True, is_active=True, first_name="Айдана",
             company_name="Салон", business_niche="beauty_salon", business_profile={"answers": {}})
db.add_all([owner, other])
db.flush()
agent = AgentConfig(user_id=owner.id, name="Нурлан", is_active=True)
agent2 = AgentConfig(user_id=other.id, name="Салон", is_active=True)
db.add_all([agent, agent2])
db.flush()
client = AgentContact(user_id=owner.id, agent_config_id=agent.id, name="Айбек", phone="+996700100100", status="new")
db.add(client)


def product(title, price, **kw):
    e = AgentKnowledgeEntry(user_id=owner.id, agent_config_id=agent.id, kind="product", title=title, body="",
                            price=price, currency="KGS", in_stock=kw.pop("in_stock", True), is_active=True, **kw)
    db.add(e)
    return e


phila = product("Филадельфия лайт", 470, collection="Классические роллы")
cola = product("Coca-Cola 1 л", 120, collection="Напитки")
eel = product("Запечённый угорь", 520, collection="Запечённые роллы", in_stock=False, stock_qty=0)
product("Пепси 0,5 л", 90, collection="Напитки")
product("Пепси 1 л", 130, collection="Напитки")
db.commit()
osvc.save_settings(db, owner.id, {"delivery_fee": 200, "free_delivery_from": 3000, "pickup_address": "Чуй 100"})
call = SipCall(direction="inbound", status="answered", user_id=owner.id, caller="996700100100", did="996704607607")
wa = SipCall(direction="inbound", status="answered", user_id=owner.id, caller=None, did="996704607607",
             call_metadata={"channel": "whatsapp"})
db.add_all([call, wa])
db.commit()

NOTIFIED = []


async def _fake_notify(owner_id, order_id):
    NOTIFIED.append(order_id)
    return True


osvc.notify_owner_new_order = _fake_notify


class Sock:
    def __init__(self, call_id, transcript=None):
        self.call_id = str(call_id) if call_id else None
        self.transcript = transcript


tr = CallTranscript()
tr.add("user", "Здравствуйте, хочу заказать две филадельфии и колу")
CTX = {"assistant_config": agent, "websocket": Sock(call.id, tr)}
ITEMS = [{"product": "Филадельфия лайт", "qty": 2}, {"product": "кола", "qty": 1}]


def run(args, ctx=None):
    return asyncio.run(fn.execute(args, ctx or CTX))


def orders_count():
    db.expire_all()
    return db.query(Order).filter(Order.user_id == owner.id).count()


r = run({"items": ITEMS, "delivery_type": "delivery"})
check("доставка без адреса — спросить адрес, заказа нет", not r["ok"] and "адрес" in r["error"] and orders_count() == 0, r)

r = run({"items": ITEMS, "delivery_type": "delivery", "address": "Ахунбаева 120, кв 5", "delivery_when": "к 19:00"})
s = r.get("summary") or {}
check("шаг 1: итог, ждём ответа клиента", r.get("needs_client_answer") and not r["ok"], r)
check("итог: позиции из меню с суммой", s.get("items") == ["Филадельфия лайт × 2: 940 сом", "Coca-Cola 1 л: 120 сом"], s)
check("итог: доставка по настройкам и сумма", s.get("delivery") == "доставка 200 сом" and s.get("total") == "1 260 сом", s)
check("итог: адрес и время", s.get("address") == "Ахунбаева 120, кв 5" and s.get("when") == "к 19:00", s)
check("шаг 1 ничего не пишет в базу", orders_count() == 0)

r = run({"items": ITEMS, "delivery_type": "delivery", "address": "Ахунбаева 120, кв 5", "client_agreed": True})
check("шаг 2 до ответа клиента — отказ", not r["ok"] and "не ответил" in (r.get("error") or "") and orders_count() == 0, r)

tr.add("assistant", "Две Филадельфии лайт и кола, с доставкой тысяча двести шестьдесят сомов. Всё верно?")
tr.add("user", "Да, всё верно, оплачу по QR")
r = run({"items": ITEMS, "delivery_type": "delivery", "address": "Ахунбаева 120, кв 5, 3 подъезд",
         "delivery_when": "к 19:00", "payment_method": "qr", "client_name": "Айбек", "note": "приборы на двоих",
         "client_agreed": True})
check("шаг 2 после ответа — заказ оформлен", r.get("ok") and r.get("order_number") == 1001 and r.get("total") == "1 260 сом", r)
db.expire_all()
o = db.query(Order).filter(Order.user_id == owner.id).first()
check("заказ: канал звонка, бот, новый", o is not None and o.channel == "call" and o.source == "bot" and o.status == "new",
      o and (o.channel, o.source, o.status))
check("заказ: карточка клиента по номеру звонка", o.contact_id == client.id and o.client_phone == "+996700100100",
      (o.contact_id, o.client_phone))
check("заказ: адрес с подъездом, время, оплата QR, приборы", o.address.endswith("3 подъезд") and o.delivery_when == "к 19:00"
      and o.payment_method == "qr" and o.note == "приборы на двоих", (o.address, o.payment_method, o.note))
check("заказ: сумма и доставка", float(o.total) == 1260 and float(o.delivery_fee) == 200)
check("владельцу — сообщение о заказе", NOTIFIED == [o.id], NOTIFIED)

r = run({"items": [{"product": "Пицца пепперони"}], "delivery_type": "pickup"})
check("блюда нет в меню — сказать клиенту", not r["ok"] and "нет в меню" in r["error"] and "Уточни" in r["error"], r)
r = run({"items": [{"product": "Pepsi"}], "delivery_type": "pickup"})
check("по звучанию похожих несколько — варианты для клиента", not r["ok"] and "Пепси 0,5 л" in r["error"]
      and "Пепси 1 л" in r["error"], r)
check("по звучанию: «кола» = «Coca-Cola 1 л», «пепси» = Pepsi",
      order_voice._fold("кола") in order_voice._fold("Coca-Cola 1 л") and order_voice._fold("Пепси") == "pepsi")
r = run({"items": [{"product": "Запечённый угорь"}], "delivery_type": "pickup"})
check("нет в наличии — понятный отказ", not r["ok"] and "нет в наличии" in r["error"], r)

r = run({"items": [{"product": "Филадельфия лайт", "qty": 1}], "delivery_type": "pickup"})
s = r.get("summary") or {}
check("самовывоз: без адреса, без доставки, адрес кафе", r.get("needs_client_answer") and s.get("delivery") == "самовывоз"
      and s.get("total") == "470 сом" and s.get("pickup_address") == "Чуй 100", s)

wtr = CallTranscript()
WCTX = {"assistant_config": agent, "websocket": Sock(wa.id, wtr)}
r = run({"items": [{"product": "Филадельфия лайт"}], "delivery_type": "pickup"}, WCTX)
check("WhatsApp со скрытого номера — просит номер", not r["ok"] and "client_phone" in r["error"], r)
args = {"items": [{"product": "Филадельфия лайт"}], "delivery_type": "pickup", "client_phone": "0555 300 300"}
r = run(args, WCTX)
wtr.add("user", "да")
r = run(dict(args, client_agreed=True), WCTX)
db.expire_all()
o2 = db.query(Order).filter(Order.user_id == owner.id, Order.number == r.get("order_number")).first() if r.get("ok") else None
check("WhatsApp: с номером — заказ, канал wa_call", o2 is not None and o2.channel == "wa_call" and o2.client_phone == "+996555300300",
      r)

# ── Конец звонка (звонок c03e8773): клиент сказал «да» на итог, агент сказал «заказ принят», а второй вызов не сделал
order_voice._PENDING.clear()
order_voice._PLACED.clear()
call_f = SipCall(direction="inbound", status="answered", user_id=owner.id, caller="996700400400", did="996704607607")
db.add(call_f)
db.commit()
trf = CallTranscript()
trf.add("user", "Хочу сет на двоих с доставкой")
CTXF = {"assistant_config": agent, "websocket": Sock(call_f.id, trf)}
FARGS = {"items": [{"product": "Филадельфия лайт", "qty": 1}], "delivery_type": "delivery",
         "address": "Валдайская 52, частный дом", "delivery_when": "к 18:00", "payment_method": "cash",
         "note": "Приборы на 2 человек"}
before = orders_count()
r = run(FARGS, CTXF)
check("конец звонка: шаг 1 — итог", r.get("needs_client_answer"), r)
check("шаг 1: «заказ ещё не оформлен» и «сразу вызови client_agreed»", "ЕЩЁ НЕ оформлен" in (r.get("next") or "")
      and "СРАЗУ" in (r.get("next") or ""), r.get("next"))
trf.add("assistant", "Филадельфия лайт, четыреста семьдесят сомов, к шести на Валдайскую. Всё верно?")
trf.add("user", "Наличными")
trf.add("assistant", "Хорошо. Всё правильно?")
trf.add("user", "Оо, оо, болот")
trf.add("assistant", "Заказыңыз кабыл алынды")
res = order_voice.finalize_call(str(call_f.id), trf)
db.expire_all()
of = db.query(Order).filter(Order.user_id == owner.id).order_by(Order.number.desc()).first()
check("конец звонка: клиент согласился, второго вызова нет — заказ оформлен кодом",
      res and res.get("order_number") and orders_count() == before + 1 and "оформлен кодом" in res["line"], res)
check("заказ кодом: адрес, время, оплата, приборы, канал, номер звонка",
      of.address.startswith("Валдайская 52") and of.delivery_when == "к 18:00" and of.payment_method == "cash"
      and of.channel == "call" and of.client_phone == "+996700400400" and "Приборы на 2" in (of.note or ""), of and of.note)
check("заказ кодом: владельцу пометка «сверьте с записью звонка»", order_voice.AUTO_NOTE in (of.note or ""), of.note)
check("конец звонка второй раз — ничего не делает", order_voice.finalize_call(str(call_f.id), trf) is None
      and orders_count() == before + 1)
# клиент отказался после итога — заказа нет
call_g = SipCall(direction="inbound", status="answered", user_id=owner.id, caller="996700500500", did="996704607607")
db.add(call_g)
db.commit()
trg = CallTranscript()
trg.add("user", "Хочу филадельфию")
run(FARGS, {"assistant_config": agent, "websocket": Sock(call_g.id, trg)})
trg.add("assistant", "Итог четыреста семьдесят. Всё верно?")
trg.add("user", "Нет, подождите, я передумал")
res = order_voice.finalize_call(str(call_g.id), trg)
check("клиент после итога отказался — заказ не оформляется", res and "не оформлен" in res["line"]
      and orders_count() == before + 1, res)
# агент сам оформил заказ — конец звонка не дублирует
call_h = SipCall(direction="inbound", status="answered", user_id=owner.id, caller="996700600600", did="996704607607")
db.add(call_h)
db.commit()
trh = CallTranscript()
trh.add("user", "Филадельфию одну")
CTXH = {"assistant_config": agent, "websocket": Sock(call_h.id, trh)}
run(FARGS, CTXH)
trh.add("assistant", "Итог четыреста семьдесят. Всё верно?")
trh.add("user", "Да")
r = run(dict(FARGS, client_agreed=True), CTXH)
check("агент оформил сам", r.get("ok"), r)
n_h = orders_count()
check("конец звонка после оформления агентом — без дубля", order_voice.finalize_call(str(call_h.id), trh) is None
      and orders_count() == n_h)
check("нет заказа на звонке — конец звонка молчит", order_voice.finalize_call("no-such-call", trh) is None)

# «Условия доставки» (Яндекс, оплачивается отдельно) — вместо «доставка бесплатно»
osvc.save_settings(db, owner.id, {"delivery_fee": 0, "delivery_note": "Яндекс Доставка, оплачивается курьеру отдельно"})
db.commit()
r = run({"items": [{"product": "Филадельфия лайт", "qty": 1}], "delivery_type": "delivery", "address": "Ахунбаева 1"},
        {"assistant_config": agent, "websocket": Sock(call_h.id, trh)})
check("доставка 0 + условия доставки — итог говорит условия, а не «бесплатно»",
      (r.get("summary") or {}).get("delivery") == "доставка: Яндекс Доставка, оплачивается курьеру отдельно", r)
osvc.save_settings(db, owner.id, {"delivery_fee": 200, "delivery_note": ""})
db.commit()
order_voice._PENDING.clear()

BCTX = {"assistant_config": agent, "websocket": None}
args = {"items": [{"product": "Coca-Cola 1 л", "qty": 2}], "delivery_type": "pickup", "client_name": "Тест"}
run(args, BCTX)
r = run(dict(args, client_agreed=True), BCTX)
check("тест в браузере: сразу после итога — подождать ответа", not r["ok"] and r.get("needs_client_answer"), r)
for v in order_voice._PENDING.values():
    v["at"] -= 3
r = run(dict(args, client_agreed=True), BCTX)
check("тест в браузере: через 2 с — оформлен", r.get("ok"), r)

r = run({"items": ITEMS, "delivery_type": "pickup"}, {"assistant_config": agent2, "websocket": None})
check("заказы выключены — администратор перезвонит", not r["ok"] and "выключены" in r["error"], r)

# ── «Как в прошлый раз» (05.12.2026): постоянный клиент звонит и просит то же самое
for items, note in (([{"title": "Филадельфия лайт", "qty": 1}, {"title": "Coca-Cola 1 л", "qty": 2}], "без соуса"),
                    ([{"title": "Филадельфия лайт", "qty": 2}], "без соуса")):
    osvc.create_order(db, owner, items=items, client_name="Нурлан", client_phone="+996555777888", delivery_type="delivery",
                      address="Токтогула 120, кв 14", payment_method="cash", note=note, source="owner")
db.commit()
rcall = SipCall(direction="inbound", status="answered", user_id=owner.id, caller="996555777888", did="996704607607")
db.add(rcall)
db.commit()
rtr = CallTranscript()
rtr.add("user", "Здравствуйте, мне как в прошлый раз и ещё колу")
RCTX = {"assistant_config": agent, "websocket": Sock(rcall.id, rtr)}
r = run({"items": [{"product": "кола"}], "delivery_type": "delivery", "repeat_last": True}, RCTX)
s = r.get("summary") or {}
check("повтор: прошлый заказ + кола, адрес и пожелание из прошлого",
      s.get("items") == ["Филадельфия лайт × 2: 940 сом", "Coca-Cola 1 л: 120 сом"] and s.get("address") == "Токтогула 120, кв 14"
      and s.get("note") == "без соуса" and "№ " in (s.get("repeated_from") or ""), s)
rtr.add("assistant", "Как в прошлый раз: две Филадельфии и кола, тысяча двести шестьдесят сомов. Верно?")
rtr.add("user", "Да")
r = run({"items": [{"product": "кола"}], "delivery_type": "delivery", "repeat_last": True, "client_agreed": True}, RCTX)
db.expire_all()
ro = db.query(Order).filter(Order.user_id == owner.id, Order.number == r.get("order_number")).first()
check("повтор оформлен: оплата наличными и пожелание как в прошлый раз", r.get("ok") and ro is not None
      and ro.payment_method == "cash" and ro.note == "без соуса" and ro.address == "Токтогула 120, кв 14",
      (r, ro and (ro.payment_method, ro.note, ro.address)))
pc = osvc.profile_card(db, ro)
check("карточка заказа: постоянный клиент, 3-й заказ, чаще берёт филадельфию, обычно без соуса",
      pc and pc["count"] == 3 and "Филадельфия лайт" in pc["top"] and pc["note"] == "без соуса"
      and pc["address"] == "Токтогула 120, кв 14" and pc["payment"].lower() == "наличными", pc)
from backend.models.agent_contact import AgentContact  # noqa: E402
rc = db.query(AgentContact).filter(AgentContact.id == ro.contact_id).first()
line = osvc.contact_orders_line(db, rc)
check("звонку и переписке: недавние заказы + «заказывал 3 раза, чаще берёт…» + repeat_last",
      "Недавние заказы клиента" in line and "заказывал у вас 3 раза" in line and "repeat_last" in line
      and "обычно просит: без соуса" in line, line)
ncall = SipCall(direction="inbound", status="answered", user_id=owner.id, caller="996777000111", did="996704607607")
db.add(ncall)
db.commit()
r = run({"items": [], "delivery_type": "delivery", "repeat_last": True},
        {"assistant_config": agent, "websocket": Sock(ncall.id, CallTranscript())})
check("повтор без прошлых заказов — спросить, что заказать", not r["ok"] and "Прошлых заказов" in r.get("error", ""), r)

# ── зоны доставки и минимальный заказ на звонке
osvc.save_settings(db, owner.id, {"min_order": 1500, "delivery_zones": [
    {"name": "Джал", "words": "Джал, Асанбай", "fee": 150, "eta": "40–60 мин"}]})
db.commit()
r = run({"items": ITEMS, "delivery_type": "delivery", "address": "мкр Джал 23"}, RCTX)
check("звонок: меньше минимального заказа — подсказка «не хватает»", not r["ok"] and "не хватает 440 сом" in r.get("error", ""), r)
r = run({"items": ITEMS + [{"product": "Филадельфия лайт", "qty": 1}], "delivery_type": "delivery", "address": "мкр Джал 23"}, RCTX)
s = r.get("summary") or {}
check("звонок: доставка по зоне и время", s.get("delivery") == "доставка 150 сом" and "40–60 мин" in (s.get("delivery_time") or ""), s)
from backend.services import agent_voice_context as avc  # noqa: E402
kb, stats = avc.build_voice_knowledge_block(db, agent)
check("знания звонка: блок «Доставка» с зонами и минимумом", "## Доставка" in kb and "Джал (Асанбай): 150 сом" in kb
      and "Минимальный заказ на доставку: 1 500 сом" in kb and stats.get("delivery"), (stats, kb[:200]))

from backend.services.agent_orchestrator import PostCallOrchestrator  # noqa: E402


class _Call:
    user_id = owner.id


class _Call2:
    user_id = other.id


check("разбор звонка: правило заказа — только когда заказы включены",
      PostCallOrchestrator._orders_on(_Call(), db) and not PostCallOrchestrator._orders_on(_Call2(), db))

db.close()
print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
