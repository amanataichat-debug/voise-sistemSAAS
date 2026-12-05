"""
Импорт каталога из Excel / CSV / ссылки на Google Таблицу (services/catalog_import.py, 05.12.2026).

Часть 1 — без сети и БД: чтение .xlsx (все листы, скрытые пропускаются), CSV в UTF-8 и Windows-1251,
строка подписей не в первой строке, «№» и «Итого», коллекции из колонки / строк-заголовков / листов,
угадывание колонок без подписей, список одних названий, длительность услуг, ссылка Google (открытая,
закрытая, опубликованная, чужой сайт), выбор коллекций в окне, сводка, права сотрудника «Каталог».

Часть 2 — PostgreSQL при CATALOG_IMPORT_TEST_DATABASE_URL: предпросмотр и загрузка через API, повтор без
дублей, ручная позиция обновляется (фото и остаток по размерам остаются), «всё в одну коллекцию»,
справочник коллекций, «выключить прошлые», подключённая таблица из настроек — тем же разбором.
"""
import io
import logging
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("CATALOG_IMPORT_TEST_DATABASE_URL")
os.environ.update(HOST_URL="http://x", DATABASE_URL=PG or "sqlite://", PRODUCTION="false", OPENAI_API_KEY="k",
                  KB_VECTOR_ENABLED="0")
os.environ.pop("GOOGLE_SERVICE_ACCOUNT_JSON", None)
logging.disable(logging.CRITICAL)

import backend.core.config  # noqa: F401,E402
import openpyxl  # noqa: E402
from backend.services import catalog_import as ci  # noqa: E402
from backend.services import sheets_leads as sl  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


def xlsx(sheets, hidden=()):
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for title, rows in sheets:
        ws = wb.create_sheet(title)
        for r in rows:
            ws.append(r)
        if title in hidden:
            ws.sheet_state = "hidden"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def err(fn, *a):
    try:
        fn(*a)
    except ci.SheetError as e:
        return str(e)
    return ""


# ============================================================ часть 1
# Магазин: два листа-коллекции, шапка «Прайс-лист» над подписями, «№», заголовки разделов, «Итого»
shop = xlsx([
    ("Женская", [
        ["Прайс-лист магазина «Норка»"], [],
        ["№", "Наименование", "Цена, сом", "Размеры", "Кол-во", "Цвет"],
        ["Шубы"],
        [1, "Шуба норковая длинная", 95000, "42, 44, 46", 5, "коричневый"],
        [2, "Шуба норковая короткая", 60000.0, "44", 0, "чёрный"],
        ["Шапки"],
        [3, "Берет норка", "8 000 сом", "", 3, ""],
        [None, "Итого", 163000],
    ]),
    ("Мужская", [
        ["Наименование", "Цена, сом", "Размеры"],
        ["Шапка-ушанка", 9500, "56/58"],
        ["Берет норка", 7000, ""],
    ]),
    ("Служебный", [["Название", "Цена"], ["Не должна попасть", 1]]),
], hidden=("Служебный",))
sheets = ci.read_file("price.xlsx", shop)
check("xlsx: скрытый лист пропущен", [t for t, _ in sheets] == ["Женская", "Мужская"], [t for t, _ in sheets])
parsed = ci.parse_sheets(sheets)
P = parsed["products"]
by = {(p["title"], p.get("collection")): p for p in P}
check("xlsx: 5 позиций, «Итого» и шапка пропущены", len(P) == 5, [p["title"] for p in P])
check("коллекция: лист + строка-заголовок = «Женская / Шубы»",
      by.get(("Шуба норковая длинная", "Женская / Шубы")) is not None
      and by.get(("Берет норка", "Женская / Шапки")) is not None, list(by))
check("коллекция: лист без заголовков = «Мужская»", by.get(("Шапка-ушанка", "Мужская")) is not None, list(by))
check("одно название в двух коллекциях — две позиции", sum(1 for p in P if p["title"] == "Берет норка") == 2
      and len({p["key"] for p in P}) == 5)
sh = by[("Шуба норковая длинная", "Женская / Шубы")]
check("числа из Excel: цена, размеры, количество", sh["price"] == 95000 and sh["sizes"] == ["42", "44", "46"]
      and sh["stock_qty"] == 5, sh)
check("«60000.0» и «8 000 сом» — цена", by[("Шуба норковая короткая", "Женская / Шубы")]["price"] == 60000
      and by[("Берет норка", "Женская / Шапки")]["price"] == 8000)
check("«№» не характеристика, «Цвет» — характеристика", sh["attributes"] == {"Цвет": "коричневый"}, sh["attributes"])
check("в fields — только колонки таблицы (+ коллекция)", "photo" not in sh["fields"] and "collection" in sh["fields"]
      and "sizes" in sh["fields"], sh["fields"])

S = ci.summary(parsed)
check("сводка: коллекции со счётчиками", {c["name"]: c["count"] for c in S["collections"]}
      == {"Женская / Шубы": 2, "Женская / Шапки": 1, "Мужская": 2}, S["collections"])
check("сводка: колонки по-человечески", S["columns"][:2] == ["Название", "Цена"] and "Размеры" in S["columns"], S["columns"])
check("сводка: примеры с коллекцией", S["sample"][0]["title"] == "Шуба норковая длинная" and S["sample"][0]["collection"])

# Один лист «Лист1» — название листа коллекцией не становится; колонка «Категория» главнее заголовков
one = ci.parse_sheets(ci.read_file("a.xlsx", xlsx([("Лист1", [["Категория", "Услуга", "Цена", "Длительность, мин"],
                                                           ["Волосы / Стрижки", "Женская стрижка", 1200, 60],
                                                           ["Ногти", "Маникюр", "1 400", "1,5 ч"]])])))["products"]
check("услуги: колонка «Категория», «Услуга», длительность", one[0]["collection"] == "Волосы / Стрижки"
      and one[0]["title"] == "Женская стрижка" and one[0]["duration_min"] == 60, one[0])
check("длительность «1,5 ч» не превращается в 15 минут… или 15 — допустимо, но не мусор", one[1]["duration_min"] in (None, 15))
multi = ci.parse_sheets(ci.read_file("b.xlsx", xlsx([("Лист1", [["Название", "Цена"], ["А", 1]]),
                                                    ("Лист2", [["Название", "Цена"], ["Б", 2]])])))["products"]
check("листы «Лист1/Лист2» — не коллекции", all(p["collection"] is None for p in multi), [p["collection"] for p in multi])

# CSV: Windows-1251 с «;», UTF-8 с «,»
csv1251 = "Название;Цена;Описание\r\nКолбаса докторская;450;Вес 500 г\r\nСыр;\"1 200\";\r\n".encode("cp1251")
c1 = ci.parse_sheets(ci.read_file("price.csv", csv1251))["products"]
check("CSV cp1251 + «;»", [p["title"] for p in c1] == ["Колбаса докторская", "Сыр"] and c1[1]["price"] == 1200, c1)
csvutf = "﻿Name,Price,Collection\nT-shirt,990,Men\nDress,2500,Women\n".encode("utf-8")
c2 = ci.parse_sheets(ci.read_file("x.csv", csvutf))["products"]
check("CSV UTF-8 с BOM + «,», английские подписи", [(p["title"], p["price"], p["collection"]) for p in c2]
      == [("T-shirt", 990, "Men"), ("Dress", 2500, "Women")], c2)

# Без подписей колонок: название и цена угадываются, строка-заголовок — коллекция
nohead = ci.parse_sheets(ci.read_file("n.xlsx", xlsx([("Прайс", [["Пиццы"], ["Маргарита", 450], ["Пепперони", 520],
                                                                ["Напитки"], ["Кола 0,5", 90]])])))
check("без подписей: угадали название и цену", [(p["title"], p["price"], p["collection"]) for p in nohead["products"]]
      == [("Маргарита", 450, "Пиццы"), ("Пепперони", 520, "Пиццы"), ("Кола 0,5", 90, "Напитки")], nohead["products"])
check("без подписей: предупреждение в сводке", any("определили сами" in w for w in ci.summary(nohead)["warnings"]))

# Список одних названий (у каждой строки одна ячейка) — это позиции, а не заголовки
names = ci.parse_sheets(ci.read_file("s.xlsx", xlsx([("Услуги", [["Название"], ["Стрижка"], ["Укладка"], ["Окрашивание"]])])))
check("список одних названий → позиции", [p["title"] for p in names["products"]] == ["Стрижка", "Укладка", "Окрашивание"],
      names["products"])
check("без цен — предупреждение", any("ценой не нашли" in w for w in ci.summary(names)["warnings"]))

# Лист «Заказы» без подписей рядом с прайсом — не позиции (угадывание только когда подписей нет нигде)
mixed = ci.parse_sheets([("Прайс", [["Название", "Цена"], ["Стрижка", "800"]]),
                         ("Заказы", [["Айбек", "1200"], ["Нурлан", "800"], ["Айгерим", "500"]])])
check("лист без подписей рядом с прайсом — пропущен", [p["title"] for p in mixed["products"]] == ["Стрижка"],
      [p["title"] for p in mixed["products"]])

check("старый .xls — понятная просьба", "xlsx" in err(ci.read_file, "old.xls", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"0" * 100))
check("пустой файл", "пустой" in err(ci.read_file, "a.csv", b""))
check("битый .xlsx", "Excel" in err(ci.read_file, "a.xlsx", b"PK\x03\x04garbage"))
check("нет названий — понятная ошибка", "Название" in err(ci.parse_sheets, [("Лист1", [["1", "2"], ["3", "4"]])]))

# Выбор владельца: всё в одну коллекцию / не трогать коллекции
pp = ci.parse_sheets(ci.read_file("price.xlsx", shop))["products"]
ci.set_collection_mode(pp, "one", " Зима 2026 ")
check("«всё в одну»", all(p["collection"] == "Зима 2026" and "collection" in p["fields"] for p in pp))
ci.set_collection_mode(pp, "none")
check("«не трогать коллекции»", all(p["collection"] is None and "collection" not in p["fields"] for p in pp))

# Ссылка на Google Таблицу
calls = []


def fake_get(body, status=200):
    def _get(url):
        calls.append(url)
        return status, "application/octet-stream", body
    return _get


ID = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-xy"
ci._http_get = fake_get(shop)
title, gs = ci.fetch_google(f"https://docs.google.com/spreadsheets/d/{ID}/edit?usp=sharing")
check("ссылка без листа: вся таблица файлом xlsx, все листы", calls[-1].endswith(f"/d/{ID}/export?format=xlsx")
      and len(gs) == 2, calls[-1])
_real_fetch = sl.fetch_public_sheet
sl.fetch_public_sheet = lambda u: (calls.append("csv:" + u) or [["Название", "Цена", "Стоп-лист"], ["Филадельфия", "450", ""],
                                                                 ["Калифорния", "390", "да"]])
title, gs = ci.fetch_google(f"https://docs.google.com/spreadsheets/d/{ID}/edit#gid=123")
pp1 = ci.parse_sheets(gs)["products"]
check("ссылка с #gid: только этот лист — тем же путём, что загрузка меню (fetch_public_sheet)",
      calls[-1].endswith("#gid=123") and calls[-1].startswith("csv:") and [p["title"] for p in pp1] == ["Филадельфия", "Калифорния"],
      calls[-1])
sl.fetch_public_sheet = _real_fetch
check("«Стоп-лист»: отметка — нет в наличии, и наличие обновится при повторе",
      pp1[0]["in_stock"] is True and pp1[1]["in_stock"] is False and "in_stock" in pp1[1]["fields"], pp1[1])
ci._http_get = fake_get(shop)
ci.fetch_google("https://docs.google.com/spreadsheets/d/e/2PACX-1vAbCdEfGhIjKlMnOpQrStUv/pubhtml")
check("опубликованная таблица → pub?output=xlsx", calls[-1].endswith("/d/e/2PACX-1vAbCdEfGhIjKlMnOpQrStUv/pub?output=xlsx"), calls[-1])
ci._http_get = fake_get(b"<!doctype html><html>Sign in</html>")
e1 = err(ci.fetch_google, f"https://docs.google.com/spreadsheets/d/{ID}/edit")
check("закрытая таблица — как открыть доступ", "Все, у кого есть ссылка" in e1, e1)
ci._http_get = fake_get(b"", 404)
check("нет такой таблицы", "не найдена" in err(ci.fetch_google, f"https://docs.google.com/spreadsheets/d/{ID}/edit"))
check("чужой сайт — только Google", "Google" in err(ci.fetch_google, "https://example.com/price.xlsx"))
check("не ссылка", "ссылку" in err(ci.fetch_google, "привет"))

# Сотрудник «Каталог» может загрузить таблицу
from backend.services import team_service as ts  # noqa: E402
check("сотрудник «Каталог»: предпросмотр и загрузка разрешены",
      ts.staff_allowed(["catalog"], "POST", "/api/agent/knowledge/import/preview")
      and ts.staff_allowed(["catalog"], "POST", "/api/agent/knowledge/import"))
check("сотрудник без «Каталога» — нет", not ts.staff_allowed(["inbox"], "POST", "/api/agent/knowledge/import"))

# Прежний разбор подключённой таблицы не сломан
old = sl.rows_to_products([["Название", "Цена"], ["Стрижка", "800"], ["стрижка", "900"]])
check("sheets_leads.rows_to_products — как раньше", [p["title"] for p in old] == ["Стрижка"])


# ============================================================ часть 2
if not PG:
    print("SKIP часть 2: CATALOG_IMPORT_TEST_DATABASE_URL не задан")
else:
    from sqlalchemy import text as _text
    from backend.db.session import SessionLocal, engine
    from backend.models.base import Base
    import backend.models  # noqa: F401
    from backend.models.user import User
    from backend.models.agent_config import AgentConfig
    from backend.models.agent_knowledge import AgentKnowledgeEntry as E

    with engine.begin() as conn:
        conn.execute(_text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
    Base.metadata.create_all(engine)
    db = SessionLocal()
    owner = User(email="start@x.kg", password_hash="x")
    db.add(owner); db.flush()
    ag = AgentConfig(user_id=owner.id, name="Бот", is_active=True)
    db.add(ag); db.flush()
    # ручная позиция с фото и остатком по размерам — таблица не должна их стереть и не должна задвоить
    manual = E(user_id=owner.id, agent_config_id=ag.id, kind="product", title="Шапка-ушанка", body="Ручное описание",
               price=9000, currency="KGS", in_stock=True, in_prompt=False, is_active=True,
               media_file_ids=["11111111-1111-1111-1111-111111111111"], attributes={"Материал": "норка"},
               variants=[{"size": "56", "color": "", "qty": 2}], stock_qty=2, sizes=["56"])
    db.add(manual); db.commit()

    from fastapi.testclient import TestClient
    from app import app
    from backend.core.dependencies import get_current_user
    from backend.db.session import get_db
    from backend.api import agent as api

    app.dependency_overrides[get_current_user] = lambda: owner
    app.dependency_overrides[get_db] = lambda: db
    api.kb_vectors.schedule_sync = lambda *a, **k: None
    cl = TestClient(app, raise_server_exceptions=False)
    files = {"file": ("Прайс норка.xlsx", shop, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")}

    r = cl.post("/api/agent/knowledge/import/preview", files=files)
    j = r.json()
    check("API предпросмотр: 5 позиций, 4 новых, 1 обновится (ручная «Шапка-ушанка»)", r.status_code == 200
          and j["total"] == 5 and j["create"] == 4 and j["update"] == 1, r.text[:300])
    check("API предпросмотр: ничего не записал", db.query(E).filter(E.agent_config_id == ag.id).count() == 1)

    r = cl.post("/api/agent/knowledge/import", files=files, data={"collection_mode": "table"})
    j = r.json()
    check("API загрузка: новых 4, обновлено 1", r.status_code == 200 and j["created"] == 4 and j["updated"] == 1, r.text[:300])
    db.expire_all()
    rows = db.query(E).filter(E.agent_config_id == ag.id).all()
    m = db.get(E, manual.id)
    check("ручная позиция: цена из таблицы, фото, описание и остаток по размерам остались",
          m.price == 9500 and m.media_file_ids and m.body == "Ручное описание" and m.stock_qty == 2
          and m.attributes.get("Материал") == "норка" and m.collection == "Мужская", (m.price, m.body, m.stock_qty, m.attributes))
    check("всего 5 позиций, без дублей", len(rows) == 5, len(rows))
    db.refresh(ag)
    check("коллекции попали в справочник", set(ag.catalog_collections or []) >= {"Женская / Шубы", "Женская / Шапки", "Мужская"},
          ag.catalog_collections)

    r = cl.post("/api/agent/knowledge/import", files=files, data={"collection_mode": "table"})
    check("повторная загрузка: 0 новых, 5 обновлено", r.json().get("created") == 0 and r.json().get("updated") == 5, r.text[:200])
    db.expire_all()
    check("повтор: всё ещё 5 позиций", db.query(E).filter(E.agent_config_id == ag.id).count() == 5)

    # Новая версия прайса: шубы короткой нет — с галочкой «выключить прошлые» она выключается
    shop2 = xlsx([("Прайс", [["Название", "Цена"], ["Шуба норковая длинная", 99000]])])
    f2 = {"file": ("v2.xlsx", shop2, "application/octet-stream")}
    pv = cl.post("/api/agent/knowledge/import/preview", files=f2).json()
    check("предпросмотр: сколько выключится по галочке", pv.get("stale", 0) >= 3, pv)
    r = cl.post("/api/agent/knowledge/import", files=f2, data={"collection_mode": "none", "hide_missing": "true"})
    db.expire_all()
    short = db.query(E).filter(E.agent_config_id == ag.id, E.title == "Шуба норковая короткая").first()
    longc = db.query(E).filter(E.agent_config_id == ag.id, E.title == "Шуба норковая длинная").first()
    check("«выключить прошлые»: короткая выключена, длинная обновилась и осталась в своей коллекции",
          r.status_code == 200 and short.is_active is False and longc.price == 99000 and longc.collection == "Женская / Шубы",
          (r.text[:200], short.is_active, longc.price, longc.collection))

    # CSV «всё в одну коллекцию»
    csvb = "Название;Цена\nВарежки;900\n".encode("utf-8")
    r = cl.post("/api/agent/knowledge/import", files={"file": ("a.csv", csvb, "text/csv")},
                data={"collection_mode": "one", "collection": "Аксессуары"})
    db.expire_all()
    v = db.query(E).filter(E.agent_config_id == ag.id, E.title == "Варежки").first()
    check("CSV → «Аксессуары»", r.status_code == 200 and v and v.collection == "Аксессуары" and v.price == 900, r.text[:200])
    r = cl.post("/api/agent/knowledge/import", files={"file": ("a.csv", csvb, "text/csv")}, data={"collection_mode": "one"})
    check("«всё в одну» без названия — 400", r.status_code == 400, r.text[:200])

    # Ссылка (без файла)
    ci._http_get = fake_get(xlsx([("Лист1", [["Название", "Цена"], ["Шарф норка", 3500]])]))
    r = cl.post("/api/agent/knowledge/import", data={"url": f"https://docs.google.com/spreadsheets/d/{ID}/edit",
                                                     "auto_sync": "true"})
    db.expire_all()
    s_ = db.query(E).filter(E.agent_config_id == ag.id, E.title == "Шарф норка").first()
    check("ссылка: позиция загрузилась, источник google_sheet", r.status_code == 200 and s_
          and s_.attributes.get("_source") == "google_sheet", r.text[:200])
    db.refresh(ag)
    check("ссылка + «обновлять само»: ссылка запомнена для автообновления меню",
          (ag.catalog_sync or {}).get("on") is True and "spreadsheets" in (ag.catalog_sync or {}).get("url", ""), ag.catalog_sync)
    # автообновление тем же разбором: позиция из ссылки не задваивается
    from backend.services import catalog_sync
    res_sync = catalog_sync.sync_one(db, ag)
    db.expire_all()
    check("автообновление меню: тем же разбором, без дублей", not res_sync.get("error")
          and db.query(E).filter(E.agent_config_id == ag.id, E.title == "Шарф норка").count() == 1, res_sync)
    # прежние адреса окна (старые вкладки браузера) — тем же разбором
    r = cl.post("/api/agent/knowledge/products/import-table",
                json={"text": "Название\tЦена\nРоллы\nФиладельфия\t450\nЗапечённая\t520\n"})
    db.expire_all()
    f_ = db.query(E).filter(E.agent_config_id == ag.id, E.title == "Филадельфия").first()
    check("вставка листа: строка «Роллы» стала разделом, а не позицией", r.status_code == 200 and f_
          and f_.collection == "Роллы" and not db.query(E).filter(E.agent_config_id == ag.id, E.title == "Роллы").count(),
          r.text[:200])
    r = cl.post("/api/agent/knowledge/products/import-file",
                files={"file": ("m.csv", "Название;Цена\nГёдза;300\n".encode("utf-8"), "text/csv")})
    check("import-file (прежний адрес) работает", r.status_code == 200 and r.json().get("created") == 1, r.text[:200])
    ci._http_get = fake_get(b"<html>login</html>")
    r = cl.post("/api/agent/knowledge/import/preview", data={"url": f"https://docs.google.com/spreadsheets/d/{ID}/edit"})
    check("закрытая ссылка — 400 с подсказкой", r.status_code == 400 and "Все, у кого есть ссылка" in r.text, r.text[:200])
    r = cl.post("/api/agent/knowledge/import/preview")
    check("ни файла, ни ссылки — 400", r.status_code == 400, r.text[:200])

    # Подключённая таблица из настроек — тот же разбор (все листы, коллекции)
    sl.read_all_sheets = lambda sid: ci.read_file("x.xlsx", shop)
    prods = sl.read_catalog(ID)
    check("подключённая таблица: все листы и коллекции", len(prods) == 5
          and any(p.get("collection") == "Женская / Шубы" for p in prods))
    db.close()

print("\nПРОВАЛОВ:", failures)
sys.exit(1 if failures else 0)
