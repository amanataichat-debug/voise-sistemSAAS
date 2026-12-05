"""Оплата заказа по QR и проверка чека (05.12.2026, суши-доставка «Суши Юми»): services/order_payment.py.

Часть 1 без БД: инструмент check_order_receipt есть у агента и в промпте, подпись QR по-русски и по-кыргызски,
«ждёт оплату» только у QR/перевода, сверка текста чека с суммой заказа.
Часть 2 — PostgreSQL при ORDER_PAY_TEST_DATABASE_URL: колонки paid_at / payment_info, настройки (получатель,
«кухня после оплаты», QR только загрузкой), create_order с оплатой по QR отдаёт QR и подпись, чек: верный →
заказ оплачен и владельцу сообщение, повтор того же чека за другой заказ, чужой получатель, мало денег, старый
чек, чужой заказ, заказ без получателя в настройках, получатель из «Настроек записи», снятая вручную оплата,
страховка «QR после разбора» (отправка, без повтора, оплаченный заказ — без QR), загрузка QR через API (сотруднику — нет).
"""
import asyncio
import json
import logging
import os
import sys
import warnings
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("ORDER_PAY_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "sqlite://", PRODUCTION="false",
                  OPENAI_API_KEY="k", KB_VECTOR_ENABLED="0", JWT_SECRET_KEY="order-pay-test-0123456789abcdef",
                  BOOKING_PUSH="0")
logging.disable(logging.CRITICAL)
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from backend.services import order_payment as op  # noqa: E402
from backend.services import order_tools  # noqa: E402
from backend.services import prepay_receipt as pr  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# ───────────────────────── часть 1 ─────────────────────────
names = {t["name"] for t in order_tools.TOOLS}
check("check_order_receipt — инструмент заказов", "check_order_receipt" in names and "check_order_receipt" in order_tools.TOOL_NAMES)
check("в промпте заказов: QR файлом с pay.caption и проверка чека", "check_order_receipt" in order_tools.PROMPT_BLOCK
      and "pay.caption" in order_tools.PROMPT_BLOCK and "не придумывай" in order_tools.PROMPT_BLOCK)


class _O:
    def __init__(self, **kw):
        self.number, self.total, self.payment_method, self.paid, self.status = 1004, 1340.0, "qr", False, "new"
        self.__dict__.update(kw)


check("подпись QR: номер, сумма, просьба прислать чек", op.caption(_O()) ==
      "Оплата заказа № 1004: 1 340 сом по QR-коду 🙏 После оплаты пришлите, пожалуйста, чек.", op.caption(_O()))
check("подпись QR по-кыргызски", "чекти жөнөтүп" in op.caption(_O(), "ky") and "1 340 сом" in op.caption(_O(), "ky"))
check("ждёт оплату: QR и перевод, не наличные, не оплаченный, не отменённый",
      op.needs_payment(_O()) and op.needs_payment(_O(payment_method="transfer"))
      and not op.needs_payment(_O(payment_method="cash")) and not op.needs_payment(_O(paid=True))
      and not op.needs_payment(_O(status="cancelled")) and not op.needs_payment(_O(status="done")))

today = datetime.now(timezone(timedelta(hours=6))).date()
ds = today.strftime("%d.%m.%Y")
RECEIPT = f"MBANK\nПеревод выполнен\nСумма 1 340 сом\nПолучатель: Айгерим Т.\n+996 700 ***456\nДата {ds} 19:42\nКвитанция № 88231977"
res = pr.check_text(RECEIPT, recipient_name="Айгерим Токтогулова", recipient_phone="+996700123456", amount_due=1340, today=today)
check("сверка чека: получатель по имени и номеру, сумма заказа, сегодня", res["ok"] and res["name"] and res["phone"], res)
res = pr.check_text(RECEIPT.replace("1 340", "1 000"), recipient_name="Айгерим", recipient_phone="", amount_due=1340, today=today)
check("сумма меньше заказа — проблема", not res["ok"] and any("1000" in p for p in res["problems"]), res["problems"])

if not PG:
    print("SKIP: часть 2 — ORDER_PAY_TEST_DATABASE_URL не задан")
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
from backend.models.agent_call import AgentCall  # noqa: E402
from backend.models.agent_file import AgentFile  # noqa: E402
from backend.models.agent_knowledge import AgentKnowledgeEntry  # noqa: E402
from backend.models.agent_whatsapp import AgentWhatsAppMessage  # noqa: E402
from backend.models.booking import BookingPage  # noqa: E402
from backend.models.order import Order  # noqa: E402
from backend.models.team import TeamMember  # noqa: E402
from backend.core.security import create_jwt_token, hash_password  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
# старая таблица orders без новых колонок — их добавит ensure_order_tables
with engine.begin() as conn:
    conn.execute(text("ALTER TABLE orders DROP COLUMN paid_at, DROP COLUMN payment_info"))

import app as app_module  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from backend.services import order_service as osvc  # noqa: E402

app_module.ensure_user_profile_columns()
app_module.ensure_team_tables()
app_module.ensure_order_tables()
cols = {r[0] for r in engine.connect().execute(text(
    "SELECT column_name FROM information_schema.columns WHERE table_name = 'orders'"))}
check("колонки paid_at и payment_info добавлены на старте", {"paid_at", "payment_info"} <= cols)
app_module.ensure_order_tables()   # повторный запуск — без ошибок

cl = TestClient(app_module.app, raise_server_exceptions=False)
now = datetime.now(timezone.utc)
db = SessionLocal()
plan = SubscriptionPlan(code="start", name="Start", price=4000, max_assistants=5, description="s", is_active=True)
db.add(plan)
db.flush()
owner = User(email="pay@yumi.kg", password_hash=hash_password("Passw0rd!"), email_verified=True, is_active=True,
             first_name="Айбек", company_name="Суши Юми", business_niche="sushi", subscription_plan_id=plan.id,
             subscription_end_date=now + timedelta(days=20))
db.add(owner)
db.flush()
agent = AgentConfig(user_id=owner.id, name="Макима")
db.add(agent)
db.flush()
azim = AgentContact(user_id=owner.id, agent_config_id=agent.id, name="Азим", phone="+996700111222", status="new")
other = AgentContact(user_id=owner.id, agent_config_id=agent.id, name="Бакыт", phone="+996700333444", status="new")
db.add_all([azim, other])
seti = AgentKnowledgeEntry(user_id=owner.id, agent_config_id=agent.id, kind="product", title="Сет ЮМИ", body="",
                           price=1340, currency="KGS", in_stock=True)
cola = AgentKnowledgeEntry(user_id=owner.id, agent_config_id=agent.id, kind="product", title="Coca-Cola 1 л", body="",
                           price=120, currency="KGS", in_stock=True)
qr = AgentFile(user_id=owner.id, agent_config_id=agent.id, source="library", kind="image", filename="qr.png",
               mime_type="image/png", storage_key="agent-files/qr.png", title=op.QR_TITLE, status="ready")
db.add_all([seti, cola, qr])
db.commit()
QR_ID = str(qr.id)
H = {"Authorization": f"Bearer {create_jwt_token(owner.id)}"}
check("ниша суши: заказы включены", osvc.orders_enabled(owner))

sent_notes = []
op._notify = lambda owner_id, order_id, amount, problems: sent_notes.append((str(order_id), amount, problems))


def receipt(txt):
    f = AgentFile(user_id=owner.id, agent_config_id=agent.id, agent_contact_id=azim.id, source="client",
                  channel="whatsapp", kind="image", filename="check.jpg", mime_type="image/jpeg",
                  storage_key="agent-files/check.jpg", extracted_text=txt, status="ready")
    db.add(f)
    db.commit()
    return str(f.id)


def tool(name, args, cid=None):
    ctx = {"user_id": str(owner.id), "surface": "postcall", "current_contact_id": str(cid or azim.id),
           "call_direction": "whatsapp_inbound", "agent_config_id": str(agent.id)}
    return json.loads(asyncio.run(order_tools.execute(name, args, ctx, db)))


# ── настройки: получатель, «кухня после оплаты», QR только загрузкой
r = cl.put("/api/orders/settings", headers=H, json={"pay_recipient_name": "Айгерим Т.", "pay_recipient_phone": "+996 700 123 456",
                                                    "pay_first": True, "pay_qr_file_id": QR_ID})
st = r.json() if r.status_code == 200 else {}
check("настройки: получатель и «кухня готовит после оплаты» сохранены", r.status_code == 200
      and st.get("pay_recipient_name") == "Айгерим Т." and st.get("pay_first") is True, r.text[:200])
check("QR через обычное сохранение не ставится (только загрузкой файла)", not st.get("pay_qr_file_id"), st.get("pay_qr_file_id"))
osvc.save_settings(db, owner.id, {"pay_qr_file_id": QR_ID}, internal=True)
db.commit()
check("QR заказа найден из настроек заказов", (op.qr_file(db, owner.id) or {}).get("file_id") == QR_ID
      and op.qr_file(db, owner.id).get("where") == "orders")

# ── заказ с оплатой по QR: агент получает QR и подпись
res = tool("create_order", {"items": [{"product": "Сет ЮМИ"}], "delivery_type": "pickup", "payment_method": "qr"})
pay = res.get("pay") or {}
check("create_order с QR: pay с file_id QR и подписью", res.get("ok") and pay.get("qr_file_id") == QR_ID
      and "чек" in pay.get("caption", "") and pay.get("amount") == 1340, res)
n1 = res["order"]["number"]
o1 = osvc.find_by_number(db, owner.id, n1)
check("«сначала оплата»: агенту — заказ ждёт оплату, не «передан»", "ждёт оплату" in res.get("say", "")
      and pay.get("waits_payment") and "передадим заказ на кухню" in pay.get("caption", ""), (res.get("say"), pay.get("caption")))
from backend.services import booking_alerts  # noqa: E402
check("кухне push «новый заказ» до оплаты не уходит", not [x for x in booking_alerts.plan_orders(db, [o1.id]) if str(o1.number) in x[2]])
txt = osvc.owner_order_text(o1, True)
check("владельцу: «ждём чек», кухня увидит после оплаты", "ждём чек" in txt and "после оплаты" in txt, txt)
res_cash = tool("create_order", {"items": [{"product": "Coca-Cola 1 л"}], "delivery_type": "pickup", "payment_method": "cash"})
check("наличными — без QR", res_cash.get("ok") and "pay" not in res_cash, res_cash)
db.query(Order).filter(Order.number == res_cash["order"]["number"]).update({"status": "done"})
db.commit()
lst = tool("list_orders", {})
check("list_orders клиента: у неоплаченного заказа по QR — pay", any(o.get("number") == n1 and o.get("pay") for o in lst.get("orders", [])), lst)
d = osvc.order_to_dict(o1)
check("в заказе: оплата онлайн, проверки ещё не было", d["pay_online"] and d["payment_check"] is None and not d["paid"])

# ── чек: чужой получатель, мало денег, старый — не проходит
bad = receipt(f"Перевод\nСумма 1 340 сом\nПолучатель: Нурлан К.\n+996 555 ***999\n{ds}\nОперация 11112222")
res = tool("check_order_receipt", {"file_id": bad})
check("чужой получатель — отказ с причиной", not res.get("ok") and any("получателя" in p for p in res.get("problems", [])), res)
db.expire_all()
o1 = osvc.find_by_number(db, owner.id, n1)
check("заказ не оплачен, причина видна в карточке", not o1.paid and (o1.payment_info or {}).get("status") == "failed"
      and osvc.order_to_dict(o1)["payment_check"]["problems"], o1.payment_info)
check("владельцу — сообщение «чек не прошёл»", sent_notes and sent_notes[-1][2], sent_notes[-1:])
low = receipt(f"Перевод\nСумма 1 000 сом\nПолучатель: Айгерим Т.\n{ds}\nОперация 33334444")
res = tool("check_order_receipt", {"file_id": low})
check("сумма меньше заказа — отказ: «сумма заказа», не «предоплата»", not res.get("ok")
      and any("1000" in p and "сумма заказа 1340" in p for p in res.get("problems", [])), res)
old_day = (today - timedelta(days=10)).strftime("%d.%m.%Y")
old = receipt(f"Перевод\nСумма 1 340 сом\nПолучатель: Айгерим Т.\n{old_day}\nОперация 55556666")
res = tool("check_order_receipt", {"file_id": old})
check("старый чек — отказ", not res.get("ok") and any("старше" in p for p in res.get("problems", [])), res)

# ── верный чек
good = receipt(RECEIPT)
sent_notes.clear()
res = tool("check_order_receipt", {"file_id": good})
db.expire_all()
o1 = osvc.find_by_number(db, owner.id, n1)
check("верный чек: заказ оплачен", res.get("ok") and o1.paid and o1.paid_at is not None, res)
check("в заказе — «оплачен по чеку», сумма из чека", (o1.payment_info or {}).get("status") == "ok"
      and o1.payment_info.get("amount") == 1340 and o1.payment_info.get("fingerprint", "").startswith("txn:"), o1.payment_info)
check("агенту: поблагодарить, заказ передан на кухню", "кухню" in res.get("next", ""), res.get("next"))
check("владельцу — сообщение об оплате", sent_notes and sent_notes[-1][0] == str(o1.id) and not sent_notes[-1][2], sent_notes)
res = tool("check_order_receipt", {"file_id": good})
check("повторный чек за оплаченный заказ — «уже получена»", res.get("ok") and res.get("already"), res)
check("подпись QR больше не нужна — заказ оплачен", op.pay_block(db, owner.id, o1) is None)

# ── тот же чек за другой заказ — нельзя
res = tool("create_order", {"items": [{"product": "Сет ЮМИ"}], "delivery_type": "pickup", "payment_method": "qr"})
n2 = res["order"]["number"]
res = tool("check_order_receipt", {"file_id": good})
check("тот же чек снова без номера — «уже засчитан за № 1001», за новый нужен свой", res.get("already")
      and f"№ {n1}" in res.get("order", "") and f"№ {n2}" in res.get("next", ""), res)
res = tool("check_order_receipt", {"file_id": good, "order_number": str(n2)})
check("тот же чек за другой заказ по номеру — отказ", not res.get("ok") and any("уже присылали" in p for p in res.get("problems", [])), res)
check("и предоплата записи этим чеком тоже не закроется", op.order_uses_receipt(db, owner.id, pr.fingerprint(RECEIPT)))

# ── чужой заказ по номеру
res = tool("check_order_receipt", {"file_id": receipt(RECEIPT.replace("88231977", "99001122")), "order_number": str(n2)},
           cid=other.id)
check("чек за заказ другого клиента — отказ", not res.get("ok") and "другого клиента" in res.get("error", ""), res)

# ── снятая вручную оплата
r = cl.patch(f"/api/orders/{o1.id}", headers=H, json={"paid": False})
db.expire_all()
o1 = osvc.find_by_number(db, owner.id, n1)
check("владелец снял оплату: paid_at сброшен, проверка помечена", r.status_code == 200 and not o1.paid and o1.paid_at is None
      and o1.payment_info.get("status") == "unmarked", (r.status_code, o1.payment_info))
r = cl.patch(f"/api/orders/{o1.id}", headers=H, json={"paid": True})
db.expire_all()
check("отметил снова — paid_at стоит", osvc.find_by_number(db, owner.id, n1).paid_at is not None)

# ── получатель не указан → администратор; из «Настроек записи» — берётся
osvc.save_settings(db, owner.id, {"pay_recipient_name": "", "pay_recipient_phone": ""})
db.commit()
res = tool("check_order_receipt", {"file_id": receipt(RECEIPT.replace("88231977", "12121212"))})
check("получатель не указан — проверить сам не может, передаёт администратору", not res.get("ok") and res.get("needs_admin"), res)
db.add(BookingPage(user_id=owner.id, slug="yumi", enabled=True,
                   settings={"prepay_recipient_name": "Айгерим Т.", "prepay_recipient_phone": "+996700123456"}))
db.commit()
check("получатель из «Настроек записи»", op.recipient(db, owner.id) == ("Айгерим Т.", "+996700123456"), op.recipient(db, owner.id))
r = cl.get("/api/orders/settings", headers=H)
check("окно настроек: QR и подсказка «получатель из записи»", r.status_code == 200 and (r.json().get("qr") or {}).get("file_id") == QR_ID
      and r.json().get("recipient_from_booking", {}).get("name") == "Айгерим Т.", r.text[:300])
res = tool("check_order_receipt", {"file_id": receipt(RECEIPT.replace("88231977", "34343434"))})
check("чек за заказ 2 по получателю из записи — оплачен", res.get("ok"), res)

# ── страховка: QR после разбора
sends = []


async def fake_send(args, user_id, agent_cfg, db_, **kw):
    sends.append(args)
    m = AgentWhatsAppMessage(agent_config_id=agent.id, agent_contact_id=uuid_of(args["agent_contact_id"]),
                             direction="outbound", body=args.get("caption") or "", attachment_id=uuid_of(args["file_id"]))
    try:
        db_.add(m)
        db_.commit()
    except Exception:
        db_.rollback()
    return {"ok": True}


def uuid_of(s):
    import uuid
    return uuid.UUID(str(s))


from backend.services import agent_tools as at  # noqa: E402
at.fn_whatsapp_send_file = fake_send
started = datetime.utcnow() - timedelta(minutes=2)
res = tool("create_order", {"items": [{"product": "Сет ЮМИ"}], "delivery_type": "pickup", "payment_method": "qr"})
n3 = res["order"]["number"]
call = AgentCall(user_id=owner.id, agent_config_id=agent.id, agent_contact_id=azim.id, status="completed")
db.add(call)
db.commit()
out = asyncio.run(op.ensure_qr_after_run(call.id, "whatsapp_inbound", started))
check("агент забыл QR — код отправил его с подписью", out and out.get("ok") and sends and sends[-1]["file_id"] == QR_ID
      and f"№ {n3}" in sends[-1]["caption"], (out, sends[-1:]))
out = asyncio.run(op.ensure_qr_after_run(call.id, "whatsapp_inbound", started))
check("QR уже ушёл — второй раз не шлём", out is None and len(sends) == 1, out)
o3 = osvc.find_by_number(db, owner.id, n3)
db.query(Order).filter(Order.id == o3.id).update({"paid": True})
db.commit()
sends.clear()
res = tool("create_order", {"items": [{"product": "Coca-Cola 1 л"}], "delivery_type": "pickup", "payment_method": "cash"})
out = asyncio.run(op.ensure_qr_after_run(call.id, "whatsapp_inbound", started))
check("наличными и оплаченные — без QR", out is None and not sends, out)

# ── загрузка QR через API; сотруднику — нельзя
from backend.services import agent_media_service  # noqa: E402
from backend.services.r2_storage import R2StorageService  # noqa: E402
R2StorageService.objects_available = staticmethod(lambda: True)
deleted = []


async def fake_store(db_, **kw):
    f = AgentFile(user_id=kw["user_id"], agent_config_id=kw["agent_config_id"], source=kw.get("source", "library"),
                  kind="image", filename=kw["filename"], mime_type=kw.get("mime"), storage_key="agent-files/new-qr.png",
                  title=kw.get("title"), status="ready")
    db_.add(f)
    db_.flush()
    return f


async def fake_delete(db_, row):
    deleted.append(str(row.id))
    db_.delete(row)
    db_.commit()


agent_media_service.store_file = fake_store
agent_media_service.delete_file = fake_delete
agent_media_service.file_link = lambda row, expires_seconds=3600: "https://r2.example/qr.png"
r = cl.post("/api/orders/settings/qr", headers=H, files={"file": ("qr.png", b"\x89PNG\r\n\x1a\nfake", "image/png")})
new_id = (r.json().get("qr") or {}).get("file_id") if r.status_code == 200 else None
check("загрузка QR: новый файл в настройках, старый удалён", r.status_code == 200 and new_id and new_id != QR_ID
      and deleted == [QR_ID] and r.json()["qr"]["url"], r.text[:300])
r = cl.post("/api/orders/settings/qr", headers=H, files={"file": ("x.txt", b"hello", "text/plain")})
check("не картинка — понятный отказ", r.status_code == 400 and "картинка" in r.text, r.text[:200])
staff = TeamMember(owner_id=owner.id, email="cook@yumi.kg", name="Повар", password_hash=hash_password("Passw0rd!"),
                   permissions=["orders"], is_active=True, token_version=1, paid_until=now + timedelta(days=20))
db.add(staff)
db.commit()
HS = {"Authorization": f"Bearer {create_jwt_token(owner.id, extra={'staff': str(staff.id), 'stv': 1})}"}
r = cl.post("/api/orders/settings/qr", headers=HS, files={"file": ("qr.png", b"\x89PNG\r\n\x1a\nfake", "image/png")})
check("сотруднику загрузка QR запрещена", r.status_code == 403, r.status_code)
r = cl.get("/api/orders", headers=HS)
check("кухня видит заказы и «кухня после оплаты»", r.status_code == 200 and r.json()["settings"].get("pay_first") is True, r.status_code)
r = cl.delete("/api/orders/settings/qr", headers=H)
check("«Убрать QR» — снова QR из файлов бота / записи", r.status_code == 200 and not osvc.get_settings(db, owner.id).get("pay_qr_file_id"),
      r.text[:200])

db.close()
print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
