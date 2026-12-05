"""Заказы магазинов и доставки (ветка 1811-niche-admin-speed).

Часть 1 (без базы): суммы и доставка, следующий шаг заказа, текст клиенту о статусе (регистр названий
не ломается), правила сотрудника для заказов.

Часть 2 (PostgreSQL, ORDERS_TEST_DATABASE_URL или AUTH_TEST_DATABASE_URL): номер по порядку с 1001; позиции из
каталога с размером/цветом; остаток резервируется при оформлении и возвращается при отмене (и снова
резервируется при возврате в работу); бот — строго по каталогу и наличию, без адреса доставки — отказ;
стадии CRM (новый → в работе → успех); API (список со счётчиками, оформление, правка состава, статус,
настройки — только владелец); сотрудник с разделом «Заказы»; инструменты бота (create/list/update,
в переписке — только текущий клиент, статус бот не меняет); аналитика (блок заказов, KPI); голосовой
помощник (get_orders, сводка).
"""
import asyncio
import json
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("ORDERS_TEST_DATABASE_URL") or os.environ.get("AUTH_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "postgresql://u:p@localhost/none",
                  PRODUCTION="true", OPENAI_API_KEY="k", JWT_SECRET_KEY="orders-test-secret-0123456789abcdef")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from backend.services import order_service as osvc  # noqa: E402
from backend.services import team_service as ts  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# ───────────────────────── часть 1 ─────────────────────────
items = [{"title": "Шуба", "price": 45000, "qty": 1}, {"title": "Шапка", "price": 2500, "qty": 2}]
cfg = dict(osvc.DEFAULT_SETTINGS, delivery_fee=300, free_delivery_from=50000)
check("сумма + доставка", osvc.totals(items, "delivery", cfg) == (50000.0, 0.0, 50000.0), osvc.totals(items, "delivery", cfg))
check("доставка до порога бесплатной", osvc.totals(items[:1], "delivery", cfg) == (45000.0, 300.0, 45300.0))
check("самовывоз без доставки", osvc.totals(items, "pickup", cfg)[1] == 0)
check("скидка вычитается", osvc.totals(items, "pickup", cfg, discount=1000)[2] == 49000.0)

# зоны доставки и минимальный заказ (05.12.2026)
zones = osvc.clean_zones([{"name": "Джал", "words": "Джал, Асанбай, 12 мкр", "fee": "200", "eta": "40–60 мин"},
                          {"name": "Центр", "words": ["Токтогула", "Киевская"], "fee": 150},
                          {"name": "", "words": ""}, "мусор"])
check("зоны: чистятся, пустые и мусор выброшены", len(zones) == 2 and zones[0]["words"] == ["Джал", "Асанбай", "12 мкр"]
      and zones[0]["fee"] == 200.0 and zones[1]["eta"] == "", zones)
zcfg = dict(osvc.DEFAULT_SETTINGS, delivery_fee=300, free_delivery_from=5000, min_order=1000, delivery_zones=zones)
check("зона по адресу: «мкр Джал-23» → Джал, «ул. Токтогула 120» → Центр, «12 мкр, дом 5» → Джал",
      osvc.zone_for(zcfg, "мкр Джал-23, кв 5")["name"] == "Джал" and osvc.zone_for(zcfg, "ул. Токтогула 120")["name"] == "Центр"
      and osvc.zone_for(zcfg, "12 мкр, дом 5")["name"] == "Джал")
check("слово зоны — с начала слова («Асанбай» не ловит «Карасанбай»)", osvc.zone_for(zcfg, "Карасанбай 7") is None)
check("цена доставки по зоне, остальные — общая, бесплатно от суммы",
      osvc.totals(items[:1], "delivery", zcfg, address="Джал 23")[1] == 0.0
      and osvc.totals([{"price": 1200, "qty": 1}], "delivery", zcfg, address="Джал 23")[1] == 200.0
      and osvc.totals([{"price": 1200, "qty": 1}], "delivery", zcfg, address="Ахунбаева 98")[1] == 300.0)
check("минимальный заказ: доставка меньше — подсказка, самовывоз — можно",
      "не хватает 400 сом" in (osvc.min_order_error(600, "delivery", zcfg) or "")
      and osvc.min_order_error(600, "pickup", zcfg) is None and osvc.min_order_error(1000, "delivery", zcfg) is None)
dt = osvc.delivery_text(dict(zcfg, pickup_address="Чуй 100"))
check("условия доставки словами: зоны с ценой и временем, остальные, бесплатно от, минимум, самовывоз",
      "- Джал (Асанбай, 12 мкр): 200 сом, обычно 40–60 мин" in dt and "- Остальные адреса: 300 сом" in dt
      and "Бесплатная доставка от 5 000 сом" in dt and "Минимальный заказ на доставку: 1 000 сом" in dt and "Самовывоз: Чуй 100" in dt, dt)
check("ничего не задано — блока нет", osvc.delivery_text(osvc.DEFAULT_SETTINGS) == "")


class _O:
    def __init__(self, **kw):
        self.__dict__.update(dict(number=1024, client_name="Асель Токтогулова", status="new", delivery_type="delivery",
                                  items=[{"title": "Шуба норковая", "size": "L", "color": "чёрный", "qty": 1, "price": 45000}],
                                  total=45300, delivery_fee=300, address="ул. Киевская 95", delivery_when="сегодня после 18:00",
                                  paid=False), **kw)


o = _O()
check("следующий шаг доставки: новый → подтверждён", osvc.next_status(o) == "confirmed")
o.status = "packed"
check("доставка: собран → в пути", osvc.next_status(o) == "delivering")
o.delivery_type = "pickup"
check("самовывоз: собран → выдан (без «в пути»)", osvc.next_status(o) == "done")
o.status = "done"
check("выдан — дальше шагов нет", osvc.next_status(o) is None)
msg = osvc.client_message(_O(), "confirmed", dict(osvc.DEFAULT_SETTINGS, payment_note="Mbank +996 700 000 000"))
check("клиенту: «принят», номер, состав столбиком с ценой, итог, адрес, оплата",
      msg.startswith("✅ Асель, заказ № 1024 подтверждён!") and "• Шуба норковая (L, чёрный): 45 000 сом" in msg
      and "Доставка: 300 сом" in msg and "Итого: 45 300 сом" in msg
      and "📍 ул. Киевская 95" in msg and "Mbank" in msg, msg)
msg = osvc.client_message(_O(), "confirmed", osvc.DEFAULT_SETTINGS, name="Азиз")
check("имя — то, что передали (одно на все сообщения), а не из заказа",
      msg.startswith("✅ Азиз, заказ № 1024") and "Асель" not in msg, msg)
msg = osvc.client_message(_O(), "confirmed", osvc.DEFAULT_SETTINGS, name="")
check("без имени — без обращения", msg.startswith("✅ Заказ № 1024"), msg)
msg = osvc.client_message(_O(), "confirmed", osvc.DEFAULT_SETTINGS, food=True)
check("еда: «принят и уже готовится»", "принят и уже готовится" in msg, msg)
msg = osvc.client_message(_O(delivery_fee=0, total=45000), "confirmed",
                          dict(osvc.DEFAULT_SETTINGS, delivery_note="Яндекс Доставка, оплата курьеру"))
check("доставка 0 + условия — условия, а не «бесплатно»",
      "Доставка: Яндекс Доставка, оплата курьеру" in msg and "бесплатно" not in msg, msg)
msg = osvc.client_message(_O(source="bot", note="без соуса · Оформлен по согласию клиента в конце звонка — сверьте с записью"),
                          "confirmed", osvc.DEFAULT_SETTINGS)
check("пожелания клиента — да, служебная пометка — нет", "без соуса" in msg and "сверьте" not in msg, msg)
msg = osvc.client_message(_O(), "confirmed", osvc.DEFAULT_SETTINGS, lang="ky", name="Азиз")
check("по-кыргызски: «кабыл алынды», «Жалпы»", "кабыл алынды" in msg and "Жалпы: 45 300 сом" in msg, msg)
msg = osvc.client_message(_O(client_name=None, delivery_type="pickup"), "packed", dict(osvc.DEFAULT_SETTINGS, pickup_address="ТЦ Ала-Тоо"))
check("клиенту: самовывоз готов, с адресом", msg.startswith("🥡 Заказ № 1024") and "можно забирать" in msg
      and "📍 ТЦ Ала-Тоо" in msg and "К оплате: 45 300 сом" in msg, msg)
check("доставка собрана — клиенту не пишем (напишем, когда курьер выехал)",
      osvc.client_message(_O(), "packed", osvc.DEFAULT_SETTINGS) == "")
msg = osvc.client_message(_O(), "delivering", osvc.DEFAULT_SETTINGS)
check("клиенту: в пути, курьер к сроку, к оплате", "уже в пути" in msg and "сегодня после 18:00" in msg
      and "К оплате: 45 300 сом" in msg, msg)
msg = osvc.client_message(_O(paid=True), "delivering", osvc.DEFAULT_SETTINGS)
check("оплачен — «Оплачено», без «К оплате»", "Оплачено" in msg and "К оплате" not in msg, msg)
msg = osvc.client_message(_O(), "done", osvc.DEFAULT_SETTINGS, food=True, company="Суши Юми")
check("еда выдана — «Приятного аппетита» с названием", "Приятного аппетита" in msg and "Суши Юми" in msg, msg)
check("об отмене клиенту не пишем автоматически", osvc.client_message(_O(), "cancelled", {}) == "")
check("уведомления: принят, готов, в пути, выдан", set(osvc.NOTIFY_ON) == {"confirmed", "packed", "delivering", "done"})
check("еда: «Принят» → «Готовится» → «Готов»", osvc.FOOD_TITLES["confirmed"] == "Готовится"
      and osvc.FOOD_TITLES["packed"] == "Готов")


class _C:
    def __init__(self, name, memory=None):
        self.name, self.memory = name, memory or {}


c = _C("Клиент 0700123456")
got = osvc.remember_order_name(c, "Азиз Токтогулов")
check("имя из заказа запоминается в карточке без имени", c.name == "Азиз Токтогулов"
      and c.memory.get("order_name") == "Азиз" and got == "Азиз Токтогулов")
got = osvc.remember_order_name(c, "Азим")
check("второй заказ: «Азим» вместо «Азиз» (распознавание) — в заказ идёт имя карточки",
      c.name == "Азиз Токтогулов" and got == "Азиз Токтогулов", (c.name, got))
got = osvc.remember_order_name(c, "Айгуль")
check("совсем другое имя (заказ для другого) — как назвали, карточку не трогаем",
      got == "Айгуль" and c.name == "Азиз Токтогулов", (c.name, got))
check("в сообщениях — имя карточки, а не из заказа", osvc.client_first_name(_O(client_name="Азим"), c) == "Азиз")
check("нет карточки — имя из заказа", osvc.client_first_name(_O(client_name="Асель Токтогулова"), None) == "Асель")
check("похожие имена: Азим/Азиз, Айбек/Айбэк — да; Азиз/Айгуль, Али/Аля — нет",
      osvc._close_names("Азим", "Азиз") and osvc._close_names("Айбек", "Айбэк")
      and not osvc._close_names("Азиз", "Айгуль") and not osvc._close_names("Али", "Аля"))
tg = osvc.owner_order_text(_O(items=[{"title": "Сет ЮМИ", "qty": 1, "price": 1340},
                                      {"title": "Coca-Cola 1 л", "qty": 2, "price": 120}],
                               total=1600, delivery_fee=0, client_phone="+996700123456", payment_method="qr",
                               note="Приборы на 3 персоны"))
check("владельцу в Telegram: позиции столбиком с суммой, итог, доставка, оплата, комментарий",
      "№ 1024" in tg and "• Сет ЮМИ: 1 340 сом" in tg and "• Coca-Cola 1 л × 2: 240 сом" in tg
      and "Итого: 1 600 сом" in tg and "Доставка: ул. Киевская 95, сегодня после 18:00" in tg
      and "Оплата: по QR" in tg and "Комментарий: Приборы на 3 персоны" in tg, tg)
tg = osvc.owner_order_text(_O(items=[{"title": f"Ролл {i}", "qty": 1, "price": 400} for i in range(18)],
                              delivery_type="pickup", payment_method=None, note=None, client_phone=None))
check("длинный заказ: 15 позиций + «и ещё 3», самовывоз, без строки оплаты",
      tg.count("• Ролл") == 15 and "• и ещё 3" in tg and "Самовывоз, сегодня после 18:00" in tg
      and "Оплата" not in tg, tg)
A = ts.staff_allowed
check("сотрудник «Заказы»: список, оформление, статус, правка", all(A(["orders"], m, p) for m, p in [
    ("GET", "/api/orders"), ("POST", "/api/orders"), ("GET", "/api/orders/products"), ("GET", "/api/orders/x"),
    ("PATCH", "/api/orders/x"), ("POST", "/api/orders/x/status"), ("GET", "/api/agent/contacts")]))
check("без раздела «Заказы» — закрыто", not A(["inbox", "crm"], "GET", "/api/orders"))
check("настройки заказов сотруднику не открыты на запись", not A(["orders"], "PUT", "/api/orders/settings"))

if not PG:
    print("SKIP: часть 2 — ORDERS_TEST_DATABASE_URL не задан")
    print(f"ПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

# ───────────────────────── часть 2 ─────────────────────────
from sqlalchemy import text  # noqa: E402
from backend.db.session import engine, SessionLocal  # noqa: E402
from backend.models.base import Base  # noqa: E402
import backend.models  # noqa: E402,F401
from backend.models.user import User  # noqa: E402
from backend.models.subscription import SubscriptionPlan  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.agent_contact import AgentContact  # noqa: E402
from backend.models.agent_knowledge import AgentKnowledgeEntry  # noqa: E402
from backend.models.order import Order  # noqa: E402
from backend.core.security import create_jwt_token, hash_password  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)

import app as app_module  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

app_module.ensure_user_profile_columns()
app_module.ensure_team_tables()
app_module.ensure_order_tables()
app_module.ensure_order_tables()
cl = TestClient(app_module.app, raise_server_exceptions=False)
now = datetime.now(timezone.utc)
db = SessionLocal()

plan = SubscriptionPlan(code="start", name="Start", price=7500, max_assistants=5, description="s", is_active=True)
db.add(plan)
db.flush()
owner = User(email="shop@norka.kg", password_hash=hash_password("Passw0rd!"), email_verified=True, is_active=True,
             first_name="Айгуль", company_name="Норка KG", business_niche="clothing", wallet_balance=100000,
             subscription_plan_id=plan.id, subscription_end_date=now + timedelta(days=20))
db.add(owner)
db.flush()
agent = AgentConfig(user_id=owner.id, name="Бот Норки")
db.add(agent)
db.flush()
contact = AgentContact(user_id=owner.id, agent_config_id=agent.id, name="Жылдыз", phone="+996700111222", status="new")
db.add(contact)
shuba = AgentKnowledgeEntry(user_id=owner.id, agent_config_id=agent.id, kind="product", title="Шуба норковая", body="",
                            price=45000, currency="KGS", in_stock=True,
                            variants=[{"size": "M", "color": "чёрный", "qty": 2}, {"size": "L", "color": "чёрный", "qty": 1}])
from backend.services import catalog_service  # noqa: E402
catalog_service.apply_variants(shuba)
hat = AgentKnowledgeEntry(user_id=owner.id, agent_config_id=agent.id, kind="product", title="Шапка-кубанка", body="",
                          price=2500, currency="KGS", in_stock=True, stock_qty=5)
scarf = AgentKnowledgeEntry(user_id=owner.id, agent_config_id=agent.id, kind="product", title="Платок", body="",
                            price=900, currency="KGS", in_stock=False, stock_qty=0)
db.add_all([shuba, hat, scarf])
db.commit()
HO = {"Authorization": f"Bearer {create_jwt_token(owner.id)}"}


def reload(row):
    db.expire_all()
    return db.query(AgentKnowledgeEntry).filter(AgentKnowledgeEntry.id == row.id).first()


def err(r):
    try:
        d = r.json()
    except Exception:
        return ""
    x = d.get("detail") or d.get("message")
    return x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)


# ── владелец оформляет заказ
r = cl.post("/api/orders", headers=HO, json={"contact_id": str(contact.id), "delivery_type": "delivery", "address": "мкр Джал 23",
                                             "delivery_when": "сегодня после 18", "payment_method": "cash",
                                             "items": [{"entry_id": str(shuba.id), "size": "L", "color": "чёрный", "qty": 1},
                                                       {"title": "кубанка", "qty": 2},
                                                       {"title": "Подарочная упаковка", "price": 300, "qty": 1}]})
j = r.json() if r.status_code == 200 else {}
o1 = j.get("order") or {}
check("заказ оформлен с номером 1001", r.status_code == 200 and o1.get("number") == 1001 and o1.get("label") == "№ 1001", r.text[:300])
check("позиции: каталог по id и по названию, своя строка", [i["title"] for i in o1.get("items", [])]
      == ["Шуба норковая", "Шапка-кубанка", "Подарочная упаковка"], o1.get("items"))
check("сумма 45 000 + 2×2 500 + 300 = 50 300", o1.get("total") == 50300 and o1.get("subtotal") == 50300, (o1.get("subtotal"), o1.get("total")))
check("следующий шаг — подтвердить", o1.get("next_status") == "confirmed")
sh, ht = reload(shuba), reload(hat)
l_left = [v for v in sh.variants if v["size"] == "L"][0]["qty"]
check("остаток зарезервирован: L чёрный 1 → 0, кубанок 5 → 3", l_left == 0 and ht.stock_qty == 3 and sh.stock_qty == 2,
      (sh.variants, ht.stock_qty))
c = db.query(AgentContact).filter(AgentContact.id == contact.id).first()
check("клиент: «Новый» → «В работе»", c.status == "active", c.status)
r = cl.post("/api/orders", headers=HO, json={"client_name": "Новая клиентка", "client_phone": "0555 123 456",
                                             "delivery_type": "pickup", "items": [{"entry_id": str(hat.id), "qty": 1}]})
o2 = r.json().get("order") if r.status_code == 200 else {}
check("второй заказ — № 1002, новый клиент заведён в CRM", r.status_code == 200 and o2.get("number") == 1002
      and o2.get("contact_id") and o2.get("client_phone") == "+996555123456", r.text[:200])
check("самовывоз без доставки", o2.get("delivery_fee") == 0 and o2.get("next_status") == "confirmed")

# ── статусы: подтвердить → собран → в пути → выдан; отмена возвращает остаток
r = cl.post(f"/api/orders/{o1['id']}/status", headers=HO, json={"status": "confirmed"})
check("подтверждён, клиенту сообщение", r.status_code == 200 and r.json()["order"]["status"] == "confirmed"
      and r.json().get("client_notified") is True, r.text[:200])
r = cl.post(f"/api/orders/{o1['id']}/status", headers=HO, json={"status": "bogus"})
check("неизвестный статус — 400", r.status_code == 400, r.status_code)
for stt in ("packed", "delivering", "done"):
    r = cl.post(f"/api/orders/{o1['id']}/status", headers=HO, json={"status": stt})
check("заказ выдан", r.status_code == 200 and r.json()["order"]["status"] == "done", r.text[:200])
c = db.query(AgentContact).filter(AgentContact.id == contact.id).first()
db.refresh(c)
check("клиент после выдачи — «Успех»", c.status == "success", c.status)
r = cl.patch(f"/api/orders/{o1['id']}", headers=HO, json={"items": [{"title": "Шуба норковая", "size": "M", "color": "чёрный"}]})
check("выданный заказ не переписывают", r.status_code == 400, r.status_code)

r = cl.post(f"/api/orders/{o2['id']}/status", headers=HO, json={"status": "cancelled", "reason": "передумала"})
check("отмена заказа", r.status_code == 200 and r.json()["order"]["status"] == "cancelled"
      and r.json()["order"]["cancel_reason"] == "передумала", r.text[:200])
check("отмена вернула кубанку на склад: 2 → 3", reload(hat).stock_qty == 3, reload(hat).stock_qty)
r = cl.post(f"/api/orders/{o2['id']}/status", headers=HO, json={"status": "new"})
check("вернуть в работу — снова резерв: 3 → 2", r.status_code == 200 and reload(hat).stock_qty == 2, reload(hat).stock_qty)

# ── правка состава пересчитывает склад и сумму
r = cl.patch(f"/api/orders/{o2['id']}", headers=HO, json={"items": [{"entry_id": str(hat.id), "qty": 3}], "paid": True,
                                                           "payment_method": "qr"})
j = r.json().get("order") if r.status_code == 200 else {}
check("правка состава: 3 кубанки, сумма 7 500, оплачен", r.status_code == 200 and j.get("total") == 7500 and j.get("paid") is True
      and j.get("payment_method") == "qr", r.text[:200])
check("склад после правки: 2 + 1 − 3 = 0, кубанок больше нет", reload(hat).stock_qty == 0 and reload(hat).in_stock is False,
      reload(hat).stock_qty)

# ── список, поиск, счётчики, товары для заказа
r = cl.get("/api/orders?q=1002", headers=HO)
check("поиск по номеру", r.status_code == 200 and [o["number"] for o in r.json()["orders"]] == [1002], r.text[:200])
r = cl.get("/api/orders?q=кубанк", headers=HO)
check("поиск по товару", r.status_code == 200 and len(r.json()["orders"]) == 2)
r = cl.get("/api/orders?q=555 123", headers=HO)
check("поиск по телефону", r.status_code == 200 and [o["number"] for o in r.json()["orders"]] == [1002], r.text[:200])
r = cl.get("/api/orders", headers=HO)
j = r.json()
check("счётчики: новый 1, выдано сегодня 1, сегодня 2", j["counts"]["new"] == 1 and j["counts"]["done_today"] == 1
      and j["counts"]["today"] == 2, j["counts"])
check("заказы включены для магазина одежды", j.get("enabled") is True and j["titles"]["packed"] == "Собран")
r = cl.get("/api/orders/products?q=шуба", headers=HO)
p = (r.json().get("products") or [{}])[0] if r.status_code == 200 else {}
check("товар для заказа: размеры и остаток по вариантам", p.get("title") == "Шуба норковая" and p.get("sizes") == ["M"]
      and {(v["size"], v["qty"]) for v in p.get("variants", [])} == {("M", 2), ("L", 0)}, p)
r = cl.get("/api/orders/summary?period=today", headers=HO)
s = r.json().get("stats") if r.status_code == 200 else {}
check("сводка дня: 2 заказа, выручка 57 800, топ — кубанка", s.get("orders") == 2 and s.get("revenue") == 57800
      and s["top"][0]["title"] == "Шапка-кубанка", s)

# ── настройки
r = cl.put("/api/orders/settings", headers=HO, json={"delivery_fee": 250, "free_delivery_from": 20000, "pickup_address": "ЦУМ, 3 этаж"})
check("настройки сохранены", r.status_code == 200 and r.json()["delivery_fee"] == 250 and r.json()["pickup_address"] == "ЦУМ, 3 этаж")
r = cl.post("/api/orders", headers=HO, json={"client_name": "Курьерская", "delivery_type": "delivery", "address": "Ахунбаева 1",
                                             "items": [{"entry_id": str(hat.id), "qty": 1}]})
check("доставка по настройке: 2 500 + 250", r.status_code == 200 and r.json()["order"]["total"] == 2750, r.text[:200])

# ── бот: строго по каталогу и наличию
from backend.services import order_tools  # noqa: E402


def tool(name, args, surface="postcall", cid=None):
    ctx = {"user_id": str(owner.id), "surface": surface, "current_contact_id": str(cid or contact.id),
           "call_direction": "whatsapp_inbound", "agent_config_id": str(agent.id)}
    return json.loads(asyncio.get_event_loop().run_until_complete(order_tools.execute(name, args, ctx, db)))


asyncio.set_event_loop(asyncio.new_event_loop())
res = tool("create_order", {"items": [{"product": "Платок"}], "delivery_type": "pickup"})
check("бот: нет в наличии — отказ", res.get("ok") is False and "нет в наличии" in res.get("error", ""), res)
res = tool("create_order", {"items": [{"product": "шуба норковая"}], "delivery_type": "pickup"})
check("бот: без размера — спросить размер", res.get("ok") is False and "размер" in res.get("error", ""), res)
res = tool("create_order", {"items": [{"product": "шуба норковая", "size": "L"}], "delivery_type": "pickup"})
check("бот: раскупленный размер — отказ", res.get("ok") is False and "нет в наличии" in res.get("error", ""), res)
res = tool("create_order", {"items": [{"product": "Сумка Gucci"}], "delivery_type": "pickup"})
check("бот: чего нет в каталоге — не выдумывает", res.get("ok") is False and "каталоге" in res.get("error", ""), res)
res = tool("create_order", {"items": [{"product": "шуба норковая", "size": "M"}], "delivery_type": "delivery"})
check("бот: доставка без адреса — спросить адрес", res.get("ok") is False and "адрес" in res.get("error", ""), res)
res = tool("create_order", {"items": [{"product": "шуба норковая", "size": "M", "qty": 1}], "delivery_type": "delivery",
                            "address": "Кок-Жар 5", "delivery_when": "завтра утром", "agent_contact_id": str(uuid.uuid4())})
o3 = res.get("order") or {}
check("бот оформил заказ и назвал номер и сумму", res.get("ok") is True and o3.get("number") == 1004
      and "№ 1004" in res.get("say", "") and "45 000 сом" in res.get("say", ""), res)   # от 20 000 доставка бесплатно
row = db.query(Order).filter(Order.number == 1004).first()
check("заказ бота — на текущего клиента, источник bot, канал whatsapp", str(row.contact_id) == str(contact.id)
      and row.source == "bot" and row.channel == "whatsapp", (row.contact_id, row.source, row.channel))
res = tool("list_orders", {})
check("бот: «где мой заказ?» — заказы текущего клиента", res.get("ok") and {x["number"] for x in res["orders"]} == {1001, 1004}, res)
res = tool("update_order", {"address": "Кок-Жар 7, кв 12"})
check("бот меняет адрес последнего открытого заказа", res.get("ok") and res["order"]["address"] == "Кок-Жар 7, кв 12", res)
res = tool("update_order", {"order_number": "1002", "cancel": True})
check("бот не трогает заказ другого клиента", res.get("ok") is False and "другого клиента" in res.get("error", ""), res)
res = tool("update_order", {"status": "done"})
check("бот не меняет статус", res.get("ok") is False and "магазин" in res.get("error", ""), res)
res = tool("update_order", {"cancel": True, "reason": "передумала"})
check("клиент отменил через бота — склад вернулся", res.get("ok") and res["order"]["status"] == "cancelled"
      and [v for v in reload(shuba).variants if v["size"] == "M"][0]["qty"] == 2, res)
res = tool("update_order", {"order_number": "1003", "status": "confirmed"}, surface="owner_chat")
check("владелец в чате меняет статус заказа", res.get("ok") and res["order"]["status"] == "confirmed", res)

# ── набор инструментов агента: заказы есть у магазина, нет у салона
from backend.services.agent_tools import build_chat_tools  # noqa: E402
names = {t["function"]["name"] for t in asyncio.get_event_loop().run_until_complete(build_chat_tools(agent, db))}
check("магазину — инструменты заказов в чате владельца (Старт)", {"create_order", "update_order", "list_orders"} <= names,
      sorted(n for n in names if "order" in n))
from backend.services.agent_prompts import build_business_block  # noqa: E402
check("в промпте бота — блок «Заказы»", "## Заказы" in build_business_block(agent, db))

# ── сотрудник с разделом «Заказы»
r = cl.post("/api/team", headers=HO, json={"name": "Курьер Бек", "email": "bek.courier@gmail.com", "password": "courier7",
                                           "permissions": ["orders"]})
check("сотрудник-курьер добавлен", r.status_code == 200, r.text[:200])
HS = {"Authorization": f"Bearer {cl.post('/api/auth/login', json={'email': 'bek.courier@gmail.com', 'password': 'courier7'}).json().get('token')}"}
r = cl.get("/api/orders", headers=HS)
check("курьер видит заказы", r.status_code == 200 and r.json()["total"] >= 3, r.status_code)
r = cl.post(f"/api/orders/{o2['id']}/status", headers=HS, json={"status": "confirmed"})
check("курьер меняет статус", r.status_code == 200, r.text[:160])
r = cl.put("/api/orders/settings", headers=HS, json={"delivery_fee": 0})
check("курьеру настройки заказов закрыты", r.status_code == 403, r.status_code)
r = cl.get("/api/agent/knowledge", headers=HS)
check("курьеру каталог не открыт", r.status_code == 403, r.status_code)
r = cl.post("/api/orders", headers=HS, json={"client_name": "От курьера", "delivery_type": "pickup",
                                             "items": [{"title": "Ремонт подкладки", "price": 500}]})
check("заказ сотрудника подписан его именем", r.status_code == 200 and r.json()["order"]["source"] == "staff"
      and r.json()["order"]["created_by"] == "Курьер Бек", r.text[:200])
me = cl.get("/api/users/me", headers=HS).json()
check("меню курьера — «Заказы»", [m["id"] for m in me["staff"]["menu"]] == ["orders"], me.get("staff"))

# ── аналитика и голос
from backend.services import analytics_service as an  # noqa: E402
rep = an.build_report(db, owner, period="7d")
od = rep.get("orders") or {}
check("аналитика: блок заказов (без отменённых)", od.get("total") == 4 and od.get("cancelled") == 1 and od.get("by_bot") == 0
      and od.get("done") == 1, {k: od.get(k) for k in ("total", "cancelled", "by_bot", "done", "revenue")})
check("аналитика: KPI «Заказы» и «Выручка по заказам»", {"orders", "order_revenue"} <= {k["id"] for k in rep["kpis"]},
      [k["id"] for k in rep["kpis"]])
check("аналитика: ряд заказов на графике", sum(rep["series"]["orders"]) == 4 and "orders" in rep["prev"])
from backend.services import owner_voice as ov  # noqa: E402
res = ov.fast_get_orders(db, owner, agent, {"period": "today"})
check("голос: заказы за сегодня с выручкой и списком", res.get("ok") and res["stats"]["orders"] == 4
      and res["card"]["items"] and "Заказы · сегодня" in res["card"]["title"], res.get("summary"))
brief = ov._brief_orders(db, owner, now)
check("голос: сводка заказов в промпте (отменённые не считаются)", "Заказов сегодня: 4" in brief, brief[:200])

# ── push о новом заказе: кухне и курьеру (раздел «Заказы») и владельцу, кроме того, кто оформил
import time  # noqa: E402
from backend.services import booking_alerts  # noqa: E402
from backend.models.team import TeamMember  # noqa: E402
SENT = []
booking_alerts.SENDER = lambda owner_id, member_id, title, body, url, tag: SENT.append((member_id, title, body, url)) or 1
booking_alerts.install()
courier_id = str(db.query(TeamMember).filter(TeamMember.email == "bek.courier@gmail.com").first().id)


def wait_sent(n=1):
    for _ in range(60):
        if len(SENT) >= n:
            return
        time.sleep(0.05)


r = cl.post("/api/orders", headers=HO, json={"client_name": "Асель", "delivery_type": "delivery", "address": "Киевская 95",
                                             "delivery_when": "к 19:00", "note": "без лука",
                                             "items": [{"title": "Шапка-кубанка"}]})
wait_sent(1)
check("заказ владельца → push курьеру: номер, сумма, состав, доставка, пожелание; владельцу — нет",
      r.status_code == 200 and any(m == courier_id and t.startswith("Новый заказ № ") and "сом" in t and "Шапка-кубанка" in b
                                   and "доставка к 19:00" in b and "без лука" in b and u.startswith("/static/orders.html?order=")
                                   for m, t, b, u in SENT) and not any(m is None for m, _, _, _ in SENT), SENT)
SENT.clear()
r = cl.post("/api/orders", headers=HS, json={"client_name": "От курьера 2", "delivery_type": "pickup",
                                             "items": [{"title": "Ремонт подкладки", "price": 500}]})
wait_sent(1)
check("заказ курьера → push владельцу, самого курьера не будим",
      r.status_code == 200 and any(m is None for m, _, _, _ in SENT) and not any(m == courier_id for m, _, _, _ in SENT), SENT)
SENT.clear()
plan_rows = booking_alerts.plan_orders(db, [r.json()["order"]["id"]], ("owner", str(owner.id)))
check("plan_orders: от владельца — только сотрудникам с «Заказами»", [m for _, m, *_ in plan_rows] == [courier_id], plan_rows)
check("в списке заказа есть время «принят на кухню»", "confirmed_at" in r.json()["order"])

# ── переписка: «как в прошлый раз» — create_order с repeat_last
import asyncio  # noqa: E402
from backend.services import order_tools as otools  # noqa: E402
c2 = AgentContact(user_id=owner.id, agent_config_id=agent.id, name="Гульнара", phone="+996700555666", status="new")
db.add(c2)
hat_row = reload(hat)
hat_row.stock_qty, hat_row.in_stock = 10, True
db.commit()
osvc.create_order(db, owner, items=[{"entry_id": str(hat.id), "qty": 1}], contact_id=str(c2.id), delivery_type="delivery",
                  address="Исанова 40", payment_method="transfer", note="позвонить за 10 минут", source="owner")
db.commit()
res = json.loads(asyncio.run(otools.execute("create_order", {"items": [], "repeat_last": True},
                                            {"user": owner, "surface": "postcall", "current_contact_id": str(c2.id),
                                             "call_direction": "whatsapp_inbound"}, db)))
db.expire_all()
last = db.query(Order).filter(Order.contact_id == c2.id).order_by(Order.number.desc()).first()
check("переписка: повтор заказа — та же позиция, адрес, оплата и пожелание", res.get("ok") and last.source == "bot"
      and [i["title"] for i in last.items] == ["Шапка-кубанка"] and last.address == "Исанова 40"
      and last.payment_method == "transfer" and last.note == "позвонить за 10 минут", (res, last.address, last.note))
check("в правилах заказов бота — «как в прошлый раз»", "repeat_last" in otools.PROMPT_BLOCK)

# ── настройки: зоны и минимальный заказ через API; бот не оформляет доставку меньше минимума
r = cl.put("/api/orders/settings", headers=HO, json={"delivery_note": "Яндекс, оплата курьеру", "min_order": 3000,
                                                     "delivery_zones": [{"name": "Джал", "words": "Джал, Асанбай", "fee": 180, "eta": "1 час"}]})
check("настройки: условия доставки, минимум и зоны сохраняются", r.status_code == 200 and r.json().get("delivery_note") == "Яндекс, оплата курьеру"
      and r.json().get("min_order") == 3000 and r.json()["delivery_zones"][0]["words"] == ["Джал", "Асанбай"], r.text[:300])
try:
    osvc.create_order(db, owner, items=[{"entry_id": str(hat.id), "qty": 1}], contact_id=str(c2.id), delivery_type="delivery",
                      address="Асанбай 10", source="bot")
    check("бот: доставка меньше минимума — отказ", False)
except osvc.OrderError as e:
    db.rollback()
    check("бот: доставка меньше минимума — отказ с подсказкой", "Минимальный заказ" in str(e), str(e))
oz = osvc.create_order(db, owner, items=[{"entry_id": str(hat.id), "qty": 2}], contact_id=str(c2.id), delivery_type="delivery",
                       address="Асанбай 10", source="owner")
db.commit()
check("владелец может оформить меньше минимума; доставка по зоне Джал — 180", float(oz.delivery_fee) == 180, oz.delivery_fee)
oz = osvc.update_order(db, owner, str(oz.id), {"address": "Ахунбаева 5"})
db.commit()
check("смена адреса — цена доставки по новой зоне (вне зон — общая 250)", float(oz.delivery_fee) == 250, oz.delivery_fee)
from backend.services.agent_prompts import build_business_block as _bbb  # noqa: E402
check("в промпте бота — условия доставки по зонам", "## Доставка" in _bbb(agent, db) and "Джал (Асанбай): 180 сом" in _bbb(agent, db))

db.close()
print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
