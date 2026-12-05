"""Меню по ссылке обновляется само (05.12.2026, суши-доставка): services/catalog_sync.py + колонка «Стоп-лист».

Часть 1 без БД: отметка «Стоп-лист» делает позицию «нет в наличии», пустая — нет.
Часть 2 — PostgreSQL при CATALOG_SYNC_TEST_DATABASE_URL: загрузка по ссылке с «Обновлять само», повторное
чтение таблицы (цена, стоп-лист, убранная строка выключается, ручные позиции не трогаются), срок следующего
обновления, ошибка доступа не трогает меню, «Обновить сейчас» и «Выключить» через API, тик.
"""
import asyncio
import logging
import os
import sys
import warnings
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("CATALOG_SYNC_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "sqlite://", PRODUCTION="false",
                  OPENAI_API_KEY="k", KB_VECTOR_ENABLED="0", JWT_SECRET_KEY="catalog-sync-test-0123456789abcdef")
logging.disable(logging.CRITICAL)
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from backend.services import sheets_leads  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# ───────────────────────── часть 1 ─────────────────────────
HEAD = ["Название", "Раздел", "Цена", "Стоп-лист"]
rows = [HEAD, ["Филадельфия", "Роллы", "520", ""], ["Угорь", "Роллы", "470", "да"], ["Кола", "Напитки", "120", "нет"],
        ["Фанта", "Напитки", "120", "+"]]
prods = {p["title"]: p for p in sheets_leads.rows_to_products(rows)}
check("стоп-лист: «да» и «+» — нет в наличии, пусто и «нет» — есть",
      prods["Угорь"]["in_stock"] is False and prods["Фанта"]["in_stock"] is False
      and prods["Филадельфия"]["in_stock"] is True and prods["Кола"]["in_stock"] is True, {k: v["in_stock"] for k, v in prods.items()})
check("колонка «Стоп-лист» не стала характеристикой", "Стоп-лист" not in prods["Угорь"]["attributes"], prods["Угорь"]["attributes"])
check("«Стоп» тоже узнаётся", sheets_leads.map_columns(["Название", "Стоп"]).get("stop") == 1)

if not PG:
    print("SKIP: часть 2 — CATALOG_SYNC_TEST_DATABASE_URL не задан")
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
from backend.models.agent_knowledge import AgentKnowledgeEntry as E  # noqa: E402
from backend.core.security import create_jwt_token, hash_password  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)

import app as app_module  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from backend.services import catalog_sync  # noqa: E402

app_module.ensure_user_profile_columns()
cl = TestClient(app_module.app, raise_server_exceptions=False)
now = datetime.now(timezone.utc)
db = SessionLocal()
plan = SubscriptionPlan(code="start", name="Start", price=4000, max_assistants=5, description="s", is_active=True)
db.add(plan)
db.flush()
owner = User(email="menu@yumi.kg", password_hash=hash_password("Passw0rd!"), email_verified=True, is_active=True,
             first_name="Айбек", company_name="Суши Юми", business_niche="sushi", subscription_plan_id=plan.id,
             subscription_end_date=now + timedelta(days=20))
db.add(owner)
db.flush()
agent = AgentConfig(user_id=owner.id, name="Макима")
db.add(agent)
db.flush()
manual = E(user_id=owner.id, agent_config_id=agent.id, kind="product", title="Сет от шефа (вручную)", body="", price=2000,
           currency="KGS", in_stock=True, is_active=True)
db.add(manual)
db.commit()
H = {"Authorization": f"Bearer {create_jwt_token(owner.id)}"}
URL = "https://docs.google.com/spreadsheets/d/1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789/edit#gid=0"

SHEET = {"rows": [HEAD, ["Филадельфия", "Роллы", "520", ""], ["Угорь", "Роллы", "470", ""], ["Кола", "Напитки", "120", ""]]}


def fake_fetch(url):
    if SHEET.get("error"):
        raise sheets_leads.SheetError(SHEET["error"])
    return [list(r) for r in SHEET["rows"]]


sheets_leads.fetch_public_sheet = fake_fetch


def items():
    db.expire_all()
    return {e.title: e for e in db.query(E).filter(E.agent_config_id == agent.id, E.kind == "product").all()}


r = cl.post("/api/agent/knowledge/products/import-url", headers=H, json={"url": URL, "auto_sync": True})
check("загрузка по ссылке с «Обновлять само»", r.status_code == 200 and r.json().get("created") == 3, r.text[:200])
st = cl.get("/api/agent/knowledge/products/sync", headers=H).json()
check("состояние: включено, ссылка сохранена, отметка времени", st.get("on") is True and st.get("url") == URL and st.get("last_at"), st)
db.expire_all()
check("сразу после загрузки обновлять не нужно", agent.id not in catalog_sync.due_agent_ids(db))

SHEET["rows"] = [HEAD, ["Филадельфия", "Роллы", "560", ""], ["Угорь", "Роллы", "470", "стоп"], ["Фанта", "Напитки", "120", ""]]
a = db.query(AgentConfig).filter(AgentConfig.id == agent.id).first()
res = catalog_sync.sync_one(db, a)
it = items()
check("обновление: новая цена, стоп-лист, новая позиция, убранная строка выключена",
      it["Филадельфия"].price == 560 and it["Угорь"].in_stock is False and it["Фанта"].is_active and not it["Кола"].is_active
      and res.get("hidden") == 1 and res.get("created") == 1, res)
check("ручная позиция не тронута", it["Сет от шефа (вручную)"].is_active and it["Сет от шефа (вручную)"].price == 2000)
check("раздел «Напитки» в справочнике коллекций", "Напитки" in (items() and db.query(AgentConfig).get(agent.id).catalog_collections or []))

# срок: last_at старше часа — пора обновлять
a = db.query(AgentConfig).filter(AgentConfig.id == agent.id).first()
s = dict(a.catalog_sync)
s["last_at"] = (now - timedelta(minutes=catalog_sync.SYNC_MINUTES + 5)).isoformat()
a.catalog_sync = s
db.commit()
check("прошёл час — агент в списке на обновление", agent.id in catalog_sync.due_agent_ids(db))

SHEET["error"] = "Таблица закрыта. В Google Таблице нажмите «Настройки доступа»…"
asyncio.run(catalog_sync.tick(db))
it = items()
st = cl.get("/api/agent/knowledge/products/sync", headers=H).json()
check("ошибка доступа: меню не тронуто, причина видна владельцу", it["Фанта"].is_active and it["Филадельфия"].price == 560
      and "закрыта" in (st.get("error") or ""), st)
check("после ошибки — следующая попытка через час, а не каждый тик", agent.id not in catalog_sync.due_agent_ids(db))

SHEET.pop("error")
SHEET["rows"] = [HEAD, ["Филадельфия", "Роллы", "580", ""], ["Угорь", "Роллы", "470", ""], ["Фанта", "Напитки", "120", ""]]
r = cl.post("/api/agent/knowledge/products/sync", headers=H, json={"now": True})
it = items()
check("«Обновить сейчас»: цена и снятый стоп-лист, ошибка сброшена", r.status_code == 200 and it["Филадельфия"].price == 580
      and it["Угорь"].in_stock is True and not r.json().get("error"), r.text[:200])
r = cl.post("/api/agent/knowledge/products/sync", headers=H, json={"on": False})
check("«Выключить»", r.status_code == 200 and r.json().get("on") is False, r.text[:200])
a = db.query(AgentConfig).filter(AgentConfig.id == agent.id).first()
db.refresh(a)
s = dict(a.catalog_sync)
s["last_at"] = (now - timedelta(hours=5)).isoformat()
a.catalog_sync = s
db.commit()
check("выключено — тик не обновляет", agent.id not in catalog_sync.due_agent_ids(db))

db.close()
print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
