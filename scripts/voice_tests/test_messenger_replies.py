"""WhatsApp / Instagram: бот отвечает быстро и не молчит новым клиентам (01.12.2026, ветка 0112-beauty-staff).

Жалоба владельцев: «бот отвечает минутами» и «некоторым новым клиентам из рекламы не отвечает вовсе».
Причины в коде: пауза «клиент ещё пишет» 15 с, «печатает…» до 6 с, ответ клиенту — после бухгалтерии (память
→ отдельный вызов модели); режим «отвечать только знакомым» по умолчанию — новый номер без карточки молча
игнорировался; автоответ WhatsApp Business / Instagram («Приветствие», ответ рекламы) приходил «с телефона
владельца» и ставил бота на паузу 30 мин; разбор, оборванный деплоем, больше не повторялся; кнопки рекламы
и корзина каталога WhatsApp отбрасывались целиком.

Часть 1 — без базы: разбор кнопок и корзины, «печатает…», провайдер модели, автоответ Instagram, промпт.
Часть 2 — PostgreSQL (MESSENGER_TEST_DATABASE_URL): настоящий _on_message на webhook-ах Evolution.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("MESSENGER_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "postgresql://u:p@localhost/none",
                  PRODUCTION="true", OPENAI_API_KEY="k", JWT_SECRET_KEY="messenger-test-secret-0123456789abcd")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")
import backend.core.config  # noqa: E402,F401
from backend.services import whatsapp_service as wa  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


def item(text=None, jid="996700111222@s.whatsapp.net", from_me=False, ts=None, mid=None, message=None, **extra):
    return dict({"key": {"remoteJid": jid, "fromMe": from_me, "id": mid or uuid.uuid4().hex[:16].upper()},
                 "pushName": "Айгуль", "messageTimestamp": int(((ts or datetime.utcnow()) - datetime(1970, 1, 1)).total_seconds()),
                 "message": message if message is not None else {"conversation": text}}, **extra)


# ───────────────────────── часть 1 ─────────────────────────
p = wa.parse_incoming(item(message={"buttonsResponseMessage": {"selectedDisplayText": "Узнать цену"}}))
check("кнопка под рекламой — текст кнопки, а не «выброшено»", p and p["text"] == "Узнать цену", p)
p = wa.parse_incoming(item(message={"templateButtonReplyMessage": {"selectedDisplayText": "Записаться"}}))
check("кнопка шаблона", p and p["text"] == "Записаться")
p = wa.parse_incoming(item(message={"listResponseMessage": {"title": "Тайский массаж"}}))
check("пункт списка", p and p["text"] == "Тайский массаж")
p = wa.parse_incoming(item(message={"orderMessage": {"itemCount": 2, "message": "Хочу эти"}}))
check("корзина каталога WhatsApp", p and "Заказ из каталога" in p["text"] and "2" in p["text"])
p = wa.parse_incoming(item(message={"reactionMessage": {"text": "👍"}}))
check("реакция по-прежнему не сообщение", p is None)
check("«печатает…» 0,8–2,5 с (было до 6 с)", wa.typing_delay_ms("да") == 830 and wa.typing_delay_ms("x" * 900) == 2500)

from backend.services import openrouter_client as orc  # noqa: E402
check("модель с инструментами — самый быстрый провайдер", orc.PROVIDER_SORT == "latency")
captured = {}


class _Resp:
    status_code = 200
    request = None

    def raise_for_status(self):
        pass

    def json(self):
        return {"choices": [{"message": {"content": "ok"}}], "usage": {}}


class _Cl:
    is_closed = False

    async def post(self, url, json=None, headers=None, timeout=None):
        captured.update(json)
        return _Resp()


orc._shared_client = lambda: _Cl()
orc.settings.OPENROUTER_API_KEY = orc.settings.OPENROUTER_API_KEY or "k"
c = orc.OpenRouterClient()
c.api_key = "k"
asyncio.run(c.chat_completion("deepseek/deepseek-v4-pro", [{"role": "user", "content": "x"}],
                              tools=[{"type": "function", "function": {"name": "f", "parameters": {}}}]))
# 05.12.2026: самый быстрый сервер — но не дороже прайса модели (provider.max_price, test_credits_cost.py)
check("запрос с инструментами: provider.sort=latency + потолок цены",
      captured.get("provider") == {"sort": "latency", "max_price": {"prompt": 0.435, "completion": 0.87}},
      captured.get("provider"))
captured.clear()
asyncio.run(c.chat_completion("deepseek/deepseek-v4-pro", [{"role": "user", "content": "x"}]))
check("без инструментов — без сортировки, только потолок цены",
      captured.get("provider") == {"max_price": {"prompt": 0.435, "completion": 0.87}}, captured.get("provider"))

src = open(os.path.join(ROOT, "backend/services/agent_orchestrator.py"), encoding="utf-8").read()
check("переписка: сначала ответ клиенту, память — в том же шаге или после", "0. СНАЧАЛА ОТВЕТЬ КЛИЕНТУ" in src)

from backend.core import instagram_poller as igp  # noqa: E402
t0 = datetime(2026, 12, 1, 12, 0, 0)
parsed = [{"own": False, "ts": t0, "text": "Здравствуйте"}, {"own": True, "ts": t0 + timedelta(seconds=3), "text": "Спасибо за сообщение!"}]
check("Instagram: мгновенный автоответ после клиента — не владелец", igp._auto_own(None, None, "c1", parsed[1], parsed))
late = {"own": True, "ts": t0 + timedelta(minutes=4), "text": "ок"}
check("Instagram: ответ через 4 минуты — владелец", not igp._auto_own(None, None, "c1", late, parsed + [late]))
check("Instagram: новые диалоги — окно 60 мин (было 15)", igp.NEW_CONVERSATION_LOOKBACK_MINUTES == 60)

from backend.services import agent_pause  # noqa: E402
check("«Отвечать через» по умолчанию 5 с", agent_pause.DEFAULT_REPLY_DELAY_SECONDS == 5)

if not PG:
    print("SKIP: часть 2 — MESSENGER_TEST_DATABASE_URL не задан")
    print(f"ПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

# ───────────────────────── часть 2: PostgreSQL ─────────────────────────
from sqlalchemy import text  # noqa: E402
from backend.db.session import engine, SessionLocal  # noqa: E402
from backend.models.base import Base  # noqa: E402
import backend.models  # noqa: E402,F401

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
import app as app_module  # noqa: E402
from backend.models.user import User  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.agent_contact import AgentContact  # noqa: E402
from backend.models.agent_call import AgentCall  # noqa: E402
from backend.models.agent_whatsapp import AgentWhatsAppAccount, AgentWhatsAppChat, AgentWhatsAppMessage  # noqa: E402
from backend.core.security import hash_password  # noqa: E402
from backend.services import whatsapp_inbound as wi  # noqa: E402
from backend.services import owner_notifications  # noqa: E402
from backend.services import agent_tools  # noqa: E402

db = SessionLocal()
u = User(email="o@wa.kg", password_hash=hash_password("Passw0rd!"), email_verified=True, is_active=True)
db.add(u)
db.flush()
ag = AgentConfig(user_id=u.id, name="Бот")
db.add(ag)
db.flush()
acc = AgentWhatsAppAccount(user_id=u.id, agent_config_id=ag.id, instance_name="inst1", status="connected", webhook_secret="s",
                           connected_at=datetime.utcnow() - timedelta(days=1), reply_scope="contacts")
db.add(acc)
db.commit()
check("новый номер WhatsApp — «отвечать всем» и пауза 5 с",
      AgentWhatsAppAccount(user_id=u.id, agent_config_id=ag.id, instance_name="x").reply_scope in (None, "all")
      and AgentWhatsAppAccount.__table__.c.reply_scope.default.arg == "all"
      and str(AgentWhatsAppAccount.__table__.c.reply_delay_seconds.server_default.arg) == "5")

DISPATCHED = []
NOTICES = []


async def fake_dispatch(account_id, chat_id, contact_id, row_id, msg, delay):
    DISPATCHED.append((chat_id, contact_id, delay))


async def fake_send(agent, db_, text_):
    NOTICES.append(text_)
    return True


wi._process_and_dispatch = fake_dispatch
owner_notifications._send = fake_send
wi.UNKNOWN_NOTICE_DELAY = 0   # 02.12.2026: «бот не ответил» ждёт автоприветствие рекламы (12 с)


async def feed(it):
    await wi._on_message(str(acc.id), it)
    await asyncio.sleep(0.05)


async def scenario():
    # 1) незнакомый номер, режим «только знакомым» — бот молчит, но владельцу сообщение
    await feed(item("Здравствуйте, сколько стоит массаж?", jid="996555000001@s.whatsapp.net"))
    await asyncio.sleep(0.2)
    # 2) клиент из рекламы, режим «только знакомым» — карточка и ответ
    ad_msg = {"extendedTextMessage": {"text": "Хочу записаться", "contextInfo": {"externalAdReply": {
        "title": "Тайский массаж -20%", "sourceUrl": "https://www.instagram.com/p/AD1/"}}}}
    await feed(item(message=ad_msg, jid="996555000002@s.whatsapp.net"))
    # 3) автоответ WhatsApp Business через 2 с — не пауза
    now = datetime.utcnow()
    await feed(item(message={"conversation": "Здравствуйте! Спасибо, что написали в Тай Сабай, ответим в течение минуты."},
                    jid="996555000002@s.whatsapp.net", from_me=True, ts=now + timedelta(seconds=2)))

asyncio.run(scenario())
db.expire_all()
chat1 = db.query(AgentWhatsAppChat).filter(AgentWhatsAppChat.remote_jid == "996555000001@s.whatsapp.net").first()
check("незнакомый номер (не реклама): без карточки и без ответа", chat1 and chat1.agent_contact_id is None
      and not any(d[0] == str(chat1.id) for d in DISPATCHED))
check("…но владельцу пришло сообщение «бот не ответил»", NOTICES and "Отвечать только знакомым" in NOTICES[0], NOTICES)
chat2 = db.query(AgentWhatsAppChat).filter(AgentWhatsAppChat.remote_jid == "996555000002@s.whatsapp.net").first()
check("клиент из рекламы: карточка заведена и ответ поставлен, хотя «только знакомым»",
      chat2 and chat2.agent_contact_id and any(d[0] == str(chat2.id) for d in DISPATCHED), DISPATCHED)
check("ответ через 5 с (новая пауза по умолчанию)", DISPATCHED and all(d[2] == 5 for d in DISPATCHED), DISPATCHED)
auto = db.query(AgentWhatsAppMessage).filter(AgentWhatsAppMessage.chat_id == chat2.id,
                                             AgentWhatsAppMessage.direction == "outbound").first()
contact2 = db.get(AgentContact, chat2.agent_contact_id)
check("автоответ WhatsApp Business записан как «auto»", auto is not None and auto.sent_by == "auto",
      auto and auto.sent_by)
check("…и бот НЕ на паузе", contact2.ai_paused_until is None, contact2.ai_paused_until)
check("автоответ не отнимает у бота право ответить (серия «без ответа»)",
      agent_tools._today_outbound_streak(db, AgentWhatsAppMessage, contact2.id) == 0)


async def owner_reply():
    await feed(item(message={"conversation": "Добрый день, Айгуль! Сейчас посмотрю окна"},
                    jid="996555000002@s.whatsapp.net", from_me=True, ts=datetime.utcnow() + timedelta(minutes=3)))

asyncio.run(owner_reply())
db.expire_all()
contact2 = db.get(AgentContact, chat2.agent_contact_id)
check("настоящий ответ владельца через 3 мин — пауза бота", contact2.ai_paused_until is not None)

# шаблон: тот же длинный текст в двух других чатах → автоответ
for n, jid in enumerate(("996555000003@s.whatsapp.net", "996555000004@s.whatsapp.net", "996555000005@s.whatsapp.net")):
    c = AgentWhatsAppChat(account_id=acc.id, remote_jid=jid, phone=jid.split("@")[0], created_via="inbound")
    db.add(c)
    db.flush()
    if n < 2:
        m = wa.store_message(db, acc, "outbound", "Мы на перерыве до 14:00, ответим чуть позже, спасибо!", chat=c,
                             sent_at=datetime.utcnow() - timedelta(hours=1))
        m.sent_by = "owner"
db.commit()
c5 = db.query(AgentWhatsAppChat).filter(AgentWhatsAppChat.remote_jid == "996555000005@s.whatsapp.net").first()
check("тот же текст уже уходил в 2 чата — «Нет на месте», автоответ",
      wi.looks_automatic(db, acc, c5, {"ts": datetime.utcnow(), "text": "Мы на перерыве до 14:00, ответим чуть позже, спасибо!"}))
check("обычная фраза владельца — не автоответ",
      not wi.looks_automatic(db, acc, c5, {"ts": datetime.utcnow(), "text": "Айгуль, приходите в 15:00"}))

# живое сообщение лечит статус
acc.status = "disconnected"
db.commit()
asyncio.run(feed(item("Ещё вопрос", jid="996555000002@s.whatsapp.net", ts=datetime.utcnow() + timedelta(minutes=4))))
db.expire_all()
check("живое сообщение при статусе «отключён» — номер снова «подключён»", db.get(AgentWhatsAppAccount, acc.id).status == "connected")

# потерянный разбор (деплой посреди ответа) — повтор один раз
cc = AgentContact(agent_config_id=ag.id, user_id=u.id, phone="+996555000009", name="Бека", status="new")
db.add(cc)
db.flush()
c9 = AgentWhatsAppChat(account_id=acc.id, remote_jid="996555000009@s.whatsapp.net", phone="996555000009",
                       agent_contact_id=cc.id, created_via="inbound")
db.add(c9)
db.flush()
old = datetime.utcnow() - timedelta(minutes=6)
m = wa.store_message(db, acc, "inbound", "Есть время сегодня?", chat=c9, agent_contact_id=cc.id, sent_at=old)
db.flush()
m.created_at = old
c9.last_dispatched_at = old
db.add(AgentCall(agent_contact_id=cc.id, agent_config_id=ag.id, user_id=u.id, status="calling", direction="inbound",
                 started_at=old + timedelta(seconds=6), created_at=old + timedelta(seconds=6),
                 postcall_log={"call_direction": "whatsapp_inbound"}))
db.commit()
lost = wi._lost_runs(datetime.utcnow())
check("оборванный разбор найден", any(x[1] == str(c9.id) for x in lost), lost)
db.expire_all()
check("…разбор помечен прерванным, чат снова «не передан»",
      db.query(AgentCall).filter(AgentCall.agent_contact_id == cc.id).first().status == "error"
      and db.get(AgentWhatsAppChat, c9.id).last_dispatched_at < old)
db.get(AgentWhatsAppChat, c9.id).last_dispatched_at = old
db.commit()
check("второй раз тот же — не повторяем", not any(x[1] == str(c9.id) for x in wi._lost_runs(datetime.utcnow())))

# закончившийся без ответа разбор (модель решила не отвечать) — не повторяем
cd = AgentContact(agent_config_id=ag.id, user_id=u.id, phone="+996555000010", name="Ок", status="new")
db.add(cd)
db.flush()
c10 = AgentWhatsAppChat(account_id=acc.id, remote_jid="996555000010@s.whatsapp.net", phone="996555000010",
                        agent_contact_id=cd.id, created_via="inbound")
db.add(c10)
db.flush()
m = wa.store_message(db, acc, "inbound", "ок спасибо", chat=c10, agent_contact_id=cd.id, sent_at=old)
db.flush()
m.created_at = old
c10.last_dispatched_at = old
db.add(AgentCall(agent_contact_id=cd.id, agent_config_id=ag.id, user_id=u.id, status="answered", direction="inbound",
                 created_at=old + timedelta(seconds=6), postcall_log={"call_direction": "whatsapp_inbound"}))
db.commit()
check("разбор закончился без ответа — не трогаем", not any(x[1] == str(c10.id) for x in wi._lost_runs(datetime.utcnow())))

# пауза 15 → 5 один раз
with engine.begin() as conn:
    conn.execute(text("DELETE FROM voksy_data_fixes")) if conn.execute(text(
        "SELECT to_regclass('voksy_data_fixes')")).scalar() else None
    conn.execute(text("UPDATE agent_whatsapp_accounts SET reply_delay_seconds = 15"))
from sqlalchemy import inspect as _insp  # noqa: E402
app_module._reply_delay_5_once(set(_insp(engine).get_table_names()))
with engine.connect() as conn:
    v = conn.execute(text("SELECT reply_delay_seconds FROM agent_whatsapp_accounts WHERE id = :i"), {"i": acc.id}).scalar()
check("старые 15 с → 5 с", v == 5, v)
with engine.begin() as conn:
    conn.execute(text("UPDATE agent_whatsapp_accounts SET reply_delay_seconds = 15"))
app_module._reply_delay_5_once(set(_insp(engine).get_table_names()))
with engine.connect() as conn:
    v = conn.execute(text("SELECT reply_delay_seconds FROM agent_whatsapp_accounts WHERE id = :i"), {"i": acc.id}).scalar()
check("…один раз: выбранные потом 15 с остаются", v == 15, v)

print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
