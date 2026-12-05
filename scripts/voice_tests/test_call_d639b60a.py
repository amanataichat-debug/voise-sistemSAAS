"""Звонок d639b60a (05.12.2026, Суши Юми, повторный звонок клиента по WhatsApp): «тянет звонок, долго считает сумму,
просчитался, говорит «колы нет», язык не за клиентом, не помнит прошлый заказ».

Часть 1 (без базы):
- бэкенд делегирования шлёт max_price: 0 — это «без границы», а не «цена ≤ 0»;
- описание place_order: find_products перед ним не нужен, пожелания («без соуса») — в note;
- мёртвая тишина после обещания агента → одна подсказка модели (не больше двух за звонок, не после вопроса);
- приветствие знакомому клиенту начинается с его заказа/записи на сегодня;
- порция из характеристик идёт в строку прайса, «Количество» (остаток) — нет.

Часть 2 (PostgreSQL, D639_TEST_DATABASE_URL; база БУДЕТ ОЧИЩЕНА):
- меню Суши Юми (52 блюда) целиком в прайсе звонка, с напитками и порцией;
- поиск по меню с max_price=0 / min_price=0 находит «Запечённый угорь», «колу», сеты на троих;
- недавние заказы клиента — в контексте звонка (с пожеланиями);
- карточка заказа отдаёт звонок, на котором его приняли, с записью.
"""
import asyncio
import os
import sys
import time
import types
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("D639_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "sqlite://", PRODUCTION="false",
                  OPENAI_API_KEY="k", JWT_SECRET_KEY="d639-test-secret-0123456789abcdef", KB_VECTOR_ENABLED="0")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
import backend.websockets.handler_live as h  # noqa: E402
import backend.websockets.live_client as lc  # noqa: E402
from backend.functions.order_voice import PlaceOrderFunction  # noqa: E402
from backend.services import agent_voice_context as avc  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# ── 1. place_order: без лишнего поиска, пожелания в note ─────────────────────────────────────────────────────
desc = PlaceOrderFunction.get_description()
params = PlaceOrderFunction.get_parameters()["properties"]
check("place_order: find_products перед ним не нужен", "find_products перед этим не нужен" in desc)
check("place_order: пожелания клиента — в note", "без соуса" in desc and "без соуса" in params["note"]["description"])
check("place_order: позиции «как сказал клиент», а не «как в find_products»",
      "find_products" not in params["items"]["description"])
from backend.services.order_tools import TOOLS as ORDER_TOOLS, PROMPT_BLOCK  # noqa: E402
co = next(t for t in ORDER_TOOLS if t["name"] == "create_order")
check("create_order переписки: пожелания в note", "без соуса" in co["parameters"]["properties"]["note"]["description"]
      and "note" in PROMPT_BLOCK)

# ── 2. приветствие знакомому — с сегодняшнего заказа ───────────────────────────────────────────────────────
cfg = types.SimpleNamespace(greeting_known_client=True, functions=[], system_prompt="", voice="cedar")
cli = lc.OpenAILiveClient.__new__(lc.OpenAILiveClient)
cli.assistant_config = cfg
g = cli.greeting_instruction("Саламатсызбы! Суши Юми, Макима. Что будем заказывать?")
check("приветствие знакомому: начать с заказа или записи на сегодня", "заказ или запись на сегодня" in g)

# ── 3. мёртвая тишина после обещания ──────────────────────────────────────────────────────────────────────
s = h.LiveVoiceSession.__new__(h.LiveVoiceSession)
now = time.time()
s.telephony, s.call_log = True, None
s._hangup_sent, s._farewell_at, s.assistant_speaking = False, None, False
s._dead_air_nudges, s._dead_air_anchor = 0, 0.0
s._first_audio_at = now - 200
s._last_user_voice_at = now - 30
s._last_audio_at = now - 8
s._backend_at = now - 20
s._assistant_turns = ["Рахмат, Баха көчөсү 195. Азыр жеткирүү менен чогуу сумманы айтып берем."]
check("агент пообещал сумму и 8 с тишины — подсказка", s._dead_air_due(now))
s._last_audio_at = now - 3
check("3 с тишины — ещё рано", not s._dead_air_due(now))
s._last_audio_at, s._backend_at = now - 8, now - 2
check("бэкенд работает (функция идёт) — не мешаем", not s._dead_air_due(now))
s._backend_at = now - 20
s._assistant_turns = ["Какой адрес доставки?"]
check("агент задал вопрос — ждём ответа клиента, не подсказываем", not s._dead_air_due(now))
s._assistant_turns = ["Сейчас скажу сумму."]
s._last_user_voice_at = now - 2
check("последним говорил клиент — модель отвечает сама", not s._dead_air_due(now))
s._last_user_voice_at = now - 30
sent = []


class _Cli:
    async def append_instructions(self, text):
        sent.append(text)


s.client = _Cli()
asyncio.run(s._nudge_dead_air(now))
check("подсказка ушла модели одна", len(sent) == 1 and "delegate to the backend right now" in sent[0])
check("та же тишина — второй подсказки нет", not s._dead_air_due(now + 5))
s._last_audio_at = now + 1
check("новая тишина после новой реплики — можно ещё раз", s._dead_air_due(now + 10))
s._dead_air_nudges = h.DEAD_AIR_MAX
check(f"не больше {h.DEAD_AIR_MAX} подсказок за звонок", not s._dead_air_due(now + 10))
s.telephony = False
s._dead_air_nudges = 0
check("в браузере (не телефон) — без подсказок", not s._dead_air_due(now + 10))

# ── 4. порция в прайсе ───────────────────────────────────────────────────────────────────────────────────
row = types.SimpleNamespace(attributes={"Порция": "24 шт", "Количество": "5"})
check("порция из характеристик", avc._portion(row) == "24 шт")
check("«Количество» — остаток, не порция", avc._portion(types.SimpleNamespace(attributes={"Количество": "5"})) == "")
check("прайс: потолок по бюджету, не 40 позиций", avc.PRICE_MAX_ITEMS >= 100)

if not PG:
    print("SKIP: часть 2 — D639_TEST_DATABASE_URL не задан")
    print(f"\nПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

# ───────────────────────── часть 2: PostgreSQL ─────────────────────────
import csv  # noqa: E402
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
from backend.core.security import hash_password  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
import app as app_module  # noqa: E402
app_module.ensure_user_profile_columns()
app_module.ensure_knowledge_v2_tables()
app_module.ensure_order_tables()

db = SessionLocal()
owner = User(email="sushi@yumi.kg", password_hash=hash_password("Passw0rd!"), email_verified=True, is_active=True,
             first_name="Нурлан", business_niche="sushi")
db.add(owner)
db.flush()
agent = AgentConfig(user_id=owner.id, name="Макима")
db.add(agent)
db.flush()
with open(os.path.join(ROOT, "docs", "sushi_yumi_menu.tsv"), encoding="utf-8") as f:
    menu = list(csv.DictReader(f, delimiter="\t"))
for i, r in enumerate(menu):
    attrs = {k: r[k] for k in ("Состав", "Порция", "Острота") if r.get(k)}
    db.add(AgentKnowledgeEntry(user_id=owner.id, agent_config_id=agent.id, kind="product", title=r["Название"],
                               body=r["Описание"], price=float(r["Цена"]), currency="KGS", in_stock=True,
                               collection=r["Раздел"], attributes=attrs, position=i, is_active=True))
contact = AgentContact(user_id=owner.id, agent_config_id=agent.id, name="Азиз", phone="+996554128222", status="new")
db.add(contact)
db.commit()

# прайс звонка: всё меню, с напитками и порцией
price = avc.build_price_block(db, agent.id)
check(f"прайс звонка: все {len(menu)} блюд (раньше 40 — напитки выпадали)", "Coca-Cola 1 л — 120 сом" in price
      and "Показаны" not in price, len(price))
check("прайс: порция в строке («Сет ЮМИ — 1 340 сом (24 шт)»)", "Сет ЮМИ — 1 340 сом (24 шт)" in price)
check("прайс: «Запечённый угорь — 470 сом»", "Запечённый угорь — 470 сом" in price)
check("прайс укладывается в свой бюджет", len(price) <= avc.PRICE_BUDGET, len(price))
check("прайс: соусы из «Дополнений» с ценой (агент знает, сколько стоит доп. соус)",
      "Спайси соус — 40 сом" in price and "Унаги соус — 40 сом" in price, price[-300:])

# поиск по меню с нулями от бэкенда делегирования (как в журнале звонка)
from backend.services import agent_knowledge_service as kb  # noqa: E402


def ask(query, **kw):
    return asyncio.run(kb.answer_products(db, agent.id, query=query, channel="call", **kw))


r1 = ask("Запечённый угорь; Запечённый лосось", max_price=0, min_price=0, limit=5, collection=None, size=None)
titles = [x["title"] for x in r1.get("results", [])]
check("max_price=0 / min_price=0 — поиск находит «Запечённый угорь» и «Запечённый лосось»",
      "Запечённый угорь" in titles and "Запечённый лосось" in titles, titles)
r2 = ask("кола", max_price=0, min_price=0)
check("«кола» находится (напитки в меню есть)", any("Cola" in x["title"] for x in r2.get("results", [])),
      [x["title"] for x in r2.get("results", [])])
r3 = ask("сеты суши, подобрать для 3 человек, состав и количество штук", max_price=0, min_price=0)
check("сеты на троих находятся", any(x["title"].startswith("Сет") for x in r3.get("results", [])),
      [x["title"] for x in r3.get("results", [])])
r4 = ask("ролл", max_price=420)
check("настоящий бюджет по-прежнему работает (до 420 сом)",
      r4.get("results") and all(x.get("price") is None or float(str(x["price"]).split()[0].replace(" ", "")) <= 420
                                for x in r4["results"]) if r4.get("results") else False)
check("строкой «0» — тоже без границы", ask("Запечённый угорь", max_price="0").get("total", 0) >= 1)

# недавние заказы клиента — в контекст звонка
from backend.services import order_service as osvc  # noqa: E402
sauce_hits = {q: [e.title for e in osvc.products(db, owner.id, q, limit=2)] for q in ("спайси соус", "унаги соус", "спайси")}
check("заказ: «спайси соус» / «унаги соус» / «спайси» — позиции «Дополнений», не роллы",
      sauce_hits["спайси соус"][:1] == ["Спайси соус"] and sauce_hits["унаги соус"][:1] == ["Унаги соус"]
      and sauce_hits["спайси"][:1] == ["Спайси соус"], sauce_hits)
now = datetime.now(timezone.utc)
o = Order(user_id=owner.id, number=1002, contact_id=contact.id, client_name="Азиз", client_phone="+996554128222",
          status="new", items=[{"title": "Запечённый угорь", "qty": 1, "price": 470},
                               {"title": "Запечённый лосось", "qty": 1, "price": 460}],
          subtotal=930, total=930, delivery_type="delivery", address="Баха 195, частный дом", delivery_when="к 19:00",
          note="без соуса, приборы на 2", source="bot", channel="wa_call", created_at=now - timedelta(minutes=10))
db.add(o)
db.commit()
line = osvc.contact_orders_line(db, contact)
check("контекст звонка: недавний заказ с номером, составом и суммой",
      "№ 1002" in line and "Запечённый угорь" in line and "930" in line, line[:160])
check("контекст звонка: пожелания и статус заказа", "без соуса" in line and "«Новый»" in line)
other = AgentContact(user_id=owner.id, agent_config_id=agent.id, name="Другой", phone="+996700000001", status="new")
db.add(other)
db.commit()
check("чужой клиент — без чужих заказов", osvc.contact_orders_line(db, other) == "")
from backend.services.sip_gateway_service import SipGatewayService  # noqa: E402
call_in = SipCall(direction="inbound", status="answered", user_id=owner.id, caller="996554128222",
                  created_at=now, answered_at=now)
block = SipGatewayService.inbound_known_contact_block(call_in, agent, db)
check("входящий от знакомого: заказ в блоке клиента", "Недавние заказы клиента" in block and "№ 1002" in block)

# карточка заказа: звонок с записью
sc = SipCall(direction="inbound", status="completed", user_id=owner.id, caller="996554128222", did="996704607607",
             created_at=now - timedelta(minutes=14), answered_at=now - timedelta(minutes=14), duration_sec=239.7,
             recording_url="https://r2.example/recordings/sip/d639.mp3", call_metadata={"channel": "whatsapp"})
far = SipCall(direction="inbound", status="completed", user_id=owner.id, caller="996554128222",
              created_at=now - timedelta(hours=5), answered_at=now - timedelta(hours=5),
              recording_url="https://r2.example/old.mp3")
db.add_all([sc, far])
db.commit()
oc = osvc.order_call(db, o)
check("карточка заказа: звонок, на котором приняли заказ, с записью",
      oc and oc["record_url"].endswith("d639.mp3") and oc["channel"] == "whatsapp" and oc["duration_sec"] == 240, oc)
o2 = Order(user_id=owner.id, number=1003, client_phone="+996700000001", status="new", items=[], subtotal=0, total=0,
           delivery_type="pickup", source="owner", created_at=now)
db.add(o2)
db.commit()
check("заказ без звонка — без записи", osvc.order_call(db, o2) is None)

from fastapi.testclient import TestClient  # noqa: E402
from backend.core.security import create_jwt_token  # noqa: E402
owner.business_profile = {"niche": "sushi", "modules": ["orders"]}
db.commit()
cl = TestClient(app_module.app, raise_server_exceptions=False)
resp = cl.get(f"/api/orders/{o.id}", headers={"Authorization": f"Bearer {create_jwt_token(owner.id)}"})
check("GET /api/orders/{id} отдаёт call с записью", resp.status_code == 200
      and (resp.json().get("order") or {}).get("call", {}).get("record_url", "").endswith("d639.mp3"),
      resp.status_code)

db.close()
print(f"\nПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
