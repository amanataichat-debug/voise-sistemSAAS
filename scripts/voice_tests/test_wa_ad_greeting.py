"""WhatsApp: клиент из рекламы Click-to-WhatsApp не остаётся без ответа (02.12.2026, ветка 0112-beauty-staff).

Жалоба владельца (скриншот +996 705 555 070): клиент пришёл из рекламы Instagram, над его сообщением —
автоприветствие WhatsApp Business «Здравствуйте! Чем мы можем вам помочь?» с карточкой «Реклама в Instagram»,
бот не ответил вовсе. «Некоторым отвечает, остальным нет».

Причины в коде:
  • карточка объявления пришла на АВТОПРИВЕТСТВИИ (fromMe), а не на сообщении клиента — fromMe с карточкой
    считался ответом владельца: бот вставал на паузу 30 мин (режим «всем»), а в режиме «только знакомым»
    сообщение клиента без карточки молча сохранялось без ответа;
  • приветствие рекламы написано РАНЬШЕ сообщения клиента, а обрабатывается позже (fromMe ждёт 5 с) —
    окно «автоответ ≤12 с после клиента» его не узнавало; строка рекламы в начале текста ломала и проверку
    «тот же текст в других чатах»; кто успевал первым — пауза или ответ — решал случай.

Часть 1 — без базы: разбор полей рекламы. Часть 2 — PostgreSQL (WA_AD_TEST_DATABASE_URL): настоящий _on_message.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("WA_AD_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "postgresql://u:p@localhost/none",
                  PRODUCTION="true", OPENAI_API_KEY="k", JWT_SECRET_KEY="wa-ad-test-secret-0123456789abcdef")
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


def item(text=None, jid="996700111222@s.whatsapp.net", from_me=False, ts=None, message=None, **extra):
    """Элемент messages.upsert в том виде, как его шлёт Evolution 2.3.7 (contextInfo — на верхнем уровне)."""
    return dict({"key": {"remoteJid": jid, "fromMe": from_me, "id": uuid.uuid4().hex[:16].upper()},
                 "pushName": "" if from_me else "Elzar Kyrgyzstan",
                 "messageTimestamp": int(((ts or datetime.utcnow()) - datetime(1970, 1, 1)).total_seconds()),
                 "message": message if message is not None else {"conversation": text}}, **extra)


GREETING = "Здравствуйте! Чем мы можем вам помочь?"
AD_CTX = {"externalAdReply": {"title": "Голосовой агент для бизнеса", "body": "Звонки и переписка 24/7",
                              "sourceType": "ad", "sourceUrl": "https://www.instagram.com/p/ADX1/",
                              "sourceApp": "instagram", "showAdAttribution": True}}

# ───────────────────────── часть 1 ─────────────────────────
p = wa.parse_incoming(item(GREETING, from_me=True, contextInfo=AD_CTX))
check("автоприветствие с карточкой: реклама распознана", p and p["ad"] and p["ad"]["source"] == "Instagram", p and p["ad"])
check("…raw_text — само приветствие, без строки рекламы", p and p["raw_text"] == GREETING, p and p["raw_text"])
check("…text — со строкой рекламы", p and p["text"].startswith("[Клиент пришёл из рекламы Instagram"))

p = wa.parse_incoming(item("Хочу подключить агента", contextInfo={"entryPointConversionSource": "ctwa_ad",
                                                                    "entryPointConversionApp": "instagram"}))
check("вход из рекламы без карточки (entryPointConversionSource=ctwa_ad) — реклама", p and p["ad"]
      and p["ad"]["source"] == "Instagram", p and p["ad"])
p = wa.parse_incoming(item("Привет", contextInfo={"ctwaPayload": "AbCd=="}))
check("ctwaPayload — реклама", p and p["ad"])
p = wa.parse_incoming(item("Привет", contextInfo={"conversionSource": "FB_Ads"}))
check("conversionSource=FB_Ads — реклама", p and p["ad"] and p["ad"]["source"] == "Instagram/Facebook")
for src in ("global_search_new_chat", "click_to_chat_link", "contact_card"):
    p = wa.parse_incoming(item("Привет", contextInfo={"entryPointConversionSource": src}))
    check(f"{src} — не реклама", p and p["ad"] is None)

ctx_g = {"externalAdReply": dict(AD_CTX["externalAdReply"], automatedGreetingMessageShown=True,
                                 greetingMessageBody=GREETING)}
p = wa.parse_incoming(item(message={"extendedTextMessage": {"text": "Хочу подключить агента", "contextInfo": ctx_g}}))
check("приветствие рекламы в сообщении клиента (greetingMessageBody) — в ad.greeting",
      p and p["ad"] and p["ad"].get("greeting") == GREETING, p and p["ad"])

if not PG:
    print("SKIP: часть 2 — WA_AD_TEST_DATABASE_URL не задан")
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
from backend.models.user import User  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.agent_contact import AgentContact  # noqa: E402
from backend.models.agent_whatsapp import AgentWhatsAppAccount, AgentWhatsAppChat, AgentWhatsAppMessage as M  # noqa: E402
from backend.core.security import hash_password  # noqa: E402
from backend.services import whatsapp_inbound as wi  # noqa: E402
from backend.services import owner_notifications  # noqa: E402
from backend.services import agent_pause  # noqa: E402

db = SessionLocal()
u = User(email="o@wa-ad.kg", password_hash=hash_password("Passw0rd!"), email_verified=True, is_active=True)
db.add(u)
db.flush()
ag = AgentConfig(user_id=u.id, name="Анри")
db.add(ag)
db.flush()
acc_c = AgentWhatsAppAccount(user_id=u.id, agent_config_id=ag.id, instance_name="inst-c", status="connected",
                             webhook_secret="s1", connected_at=datetime.utcnow() - timedelta(days=30),
                             reply_scope="contacts")
db.add(acc_c)
u2 = User(email="o2@wa-ad.kg", password_hash=hash_password("Passw0rd!"), email_verified=True, is_active=True)
db.add(u2)
db.flush()
ag2 = AgentConfig(user_id=u2.id, name="Бот")
db.add(ag2)
db.flush()
acc_a = AgentWhatsAppAccount(user_id=u2.id, agent_config_id=ag2.id, instance_name="inst-a", status="connected",
                             webhook_secret="s2", connected_at=datetime.utcnow() - timedelta(days=30),
                             reply_scope="all")
db.add(acc_a)
db.commit()

DISPATCHED, SCHEDULED, NOTICES = [], [], []


async def fake_dispatch(account_id, chat_id, contact_id, row_id, msg, delay):
    DISPATCHED.append(chat_id)


def fake_schedule(account_id, chat_id, contact_id, delay):
    SCHEDULED.append(chat_id)


async def fake_send(agent, db_, text_):
    NOTICES.append(text_)
    return True


wi._process_and_dispatch = fake_dispatch
wi._schedule_dispatch = fake_schedule
owner_notifications._send = fake_send
wi.UNKNOWN_NOTICE_DELAY = 0.3


async def feed(acc, *items, gap=0.0):
    tasks = []
    for it in items:
        tasks.append(asyncio.create_task(wi._on_message(str(acc.id), it)))
        if gap:
            await asyncio.sleep(gap)
    await asyncio.gather(*tasks)
    await asyncio.sleep(0.6)


def chat_of(acc, jid):
    db.expire_all()
    return db.query(AgentWhatsAppChat).filter(AgentWhatsAppChat.account_id == acc.id,
                                              AgentWhatsAppChat.remote_jid == jid).first()


def rows(chat):
    return db.query(M).filter(M.chat_id == chat.id).order_by(M.created_at.asc()).all()


now = datetime.utcnow()

# A) «только знакомым», как на скриншоте: приветствие с карточкой написано за 40 с до клиента, вебхуки пришли
#    вместе (fromMe обрабатывается на 5 с позже) — сообщение клиента сначала без карточки, потом его подбирают.
J1 = "996705555070@s.whatsapp.net"
wi.UNKNOWN_NOTICE_DELAY = 5.3   # сообщение «бот не ответил» проверяется уже ПОСЛЕ приветствия (fromMe ждёт 5 с)
asyncio.run(feed(acc_c,
                 item(GREETING, jid=J1, from_me=True, ts=now - timedelta(seconds=40), contextInfo=AD_CTX),
                 item("Здравствуйте! Хочу подключить агента для звонков и переписки с клиентами.", jid=J1, ts=now)))
c1 = chat_of(acc_c, J1)
r1 = rows(c1)
check("A: клиент из рекламы заведён, хотя «только знакомым»", c1 and c1.agent_contact_id is not None)
check("A: сообщение клиента привязано к карточке", all(m.agent_contact_id == c1.agent_contact_id for m in r1))
check("A: разбор поставлен (бот ответит)", str(c1.id) in SCHEDULED, SCHEDULED)
check("A: приветствие — «auto», не «владелец»", any(m.direction == "outbound" and m.sent_by == "auto" for m in r1)
      and not any(m.sent_by == "owner" for m in r1), [(m.direction, m.sent_by) for m in r1])
check("A: в треде приветствие стоит ДО сообщения клиента", [m.direction for m in r1] == ["outbound", "inbound"],
      [m.direction for m in r1])
inb = [m for m in r1 if m.direction == "inbound"][0]
check("A: у сообщения клиента строка рекламы (бот и аналитика знают источник)",
      inb.body.startswith(wi.AD_MARK) and "Хочу подключить" in inb.body, inb.body)
contact1 = db.get(AgentContact, c1.agent_contact_id)
check("A: бот не на паузе", not agent_pause.is_paused(contact1))
check("A: владельцу НЕ пришло ложное «бот не ответил»", not NOTICES, NOTICES)
wi.UNKNOWN_NOTICE_DELAY = 0.3

# B) «всем»: приветствие с карточкой пришло первым, через 20 с — сообщение клиента без карточки.
J2 = "996705000002@s.whatsapp.net"
asyncio.run(feed(acc_a, item(GREETING, jid=J2, from_me=True, ts=now - timedelta(seconds=20), contextInfo=AD_CTX)))
asyncio.run(feed(acc_a, item("Сколько стоит?", jid=J2, ts=now)))
c2 = chat_of(acc_a, J2)
r2 = rows(c2)
contact2 = db.get(AgentContact, c2.agent_contact_id)
check("B: приветствие рекламы первым — бот НЕ на паузе (раньше 30 мин тишины)", not agent_pause.is_paused(contact2),
      contact2.ai_paused_until)
check("B: сообщение клиента ушло боту", str(c2.id) in DISPATCHED, DISPATCHED)
inb2 = [m for m in r2 if m.direction == "inbound"][0]
check("B: строка рекламы перенесена на первое сообщение клиента", inb2.body.startswith(wi.AD_MARK), inb2.body)
check("B: приветствие — «auto»", [m.sent_by for m in r2 if m.direction == "outbound"] == ["auto"])

# C) приветствие пришло первым БЕЗ карточки (поставило «паузу владельца»), карточка — у сообщения клиента:
#    пауза снимается, приветствие перезаписывается в «auto».
J3 = "996705000003@s.whatsapp.net"
asyncio.run(feed(acc_a, item(GREETING, jid=J3, from_me=True, ts=now - timedelta(seconds=25))))
c3 = chat_of(acc_a, J3)
contact3 = db.get(AgentContact, c3.agent_contact_id)
check("C: (до сообщения клиента приветствие выглядит как владелец — пауза)", agent_pause.is_paused(contact3))
asyncio.run(feed(acc_a, item(message={"extendedTextMessage": {"text": "Хочу узнать цену"}}, jid=J3, ts=now,
                             contextInfo=AD_CTX)))
db.expire_all()
contact3 = db.get(AgentContact, c3.agent_contact_id)
check("C: клиент из рекламы — пауза снята", not agent_pause.is_paused(contact3), contact3.ai_paused_until)
check("C: приветствие стало «auto»", [m.sent_by for m in rows(c3) if m.direction == "outbound"] == ["auto"])
check("C: сообщение ушло боту", str(c3.id) in DISPATCHED)

# D) карточка и текст приветствия — внутри сообщения клиента (отдельного приветствия нет): приветствие в треде.
J4 = "996705000004@s.whatsapp.net"
asyncio.run(feed(acc_c, item(message={"extendedTextMessage": {"text": "Здравствуйте, расскажите подробнее"}},
                             jid=J4, ts=now, contextInfo=ctx_g)))
c4 = chat_of(acc_c, J4)
r4 = rows(c4)
check("D: клиент заведён и ушёл боту", c4.agent_contact_id is not None and str(c4.id) in DISPATCHED)
check("D: приветствие, которое он видел, — в треде до его сообщения",
      [(m.direction, m.sent_by) for m in r4] == [("outbound", "auto"), ("inbound", None)] and r4[0].body == GREETING,
      [(m.direction, m.sent_by, m.body[:30]) for m in r4])
# то же приветствие отдельным fromMe-сообщением — не дублируется и паузы не ставит
asyncio.run(feed(acc_c, item(GREETING, jid=J4, from_me=True, ts=now - timedelta(seconds=30), contextInfo=AD_CTX)))
check("D: повторное приветствие не задвоилось", len([m for m in rows(c4) if m.direction == "outbound"]) == 1)
asyncio.run(feed(acc_c, item(message={"extendedTextMessage": {"text": "Алло?"}}, jid=J4,
                             ts=now + timedelta(minutes=1), contextInfo=ctx_g)))
last = rows(c4)[-1]
check("D: строка рекламы — только у первого сообщения", last.direction == "inbound" and last.body == "Алло?", last.body)

# E) приветствие БЕЗ карточки, но написано раньше сообщения клиента и пришло после него — автоответ, не владелец.
J5 = "996705000005@s.whatsapp.net"
asyncio.run(feed(acc_a,
                 item("Добрый день! Спасибо за обращение, скоро ответим.", jid=J5, from_me=True,
                      ts=now - timedelta(seconds=40)),
                 item("Здравствуйте", jid=J5, ts=now)))
c5 = chat_of(acc_a, J5)
contact5 = db.get(AgentContact, c5.agent_contact_id)
check("E: приветствие, написанное раньше клиента, — «auto», бот не на паузе",
      [m.sent_by for m in rows(c5) if m.direction == "outbound"] == ["auto"] and not agent_pause.is_paused(contact5))

# F) настоящий ответ владельца через 3 минуты — по-прежнему пауза
asyncio.run(feed(acc_a, item("Айбек, сейчас посмотрю и напишу", jid=J5, from_me=True, ts=now + timedelta(minutes=3))))
db.expire_all()
check("F: живой ответ владельца — пауза бота как раньше", agent_pause.is_paused(db.get(AgentContact, c5.agent_contact_id)))

# G) «только знакомым», не реклама — бот молчит, владельцу сообщение (как раньше)
NOTICES.clear()
J6 = "996705000006@s.whatsapp.net"
asyncio.run(feed(acc_c, item("Добрый день", jid=J6, ts=now)))
c6 = chat_of(acc_c, J6)
check("G: не реклама, «только знакомым» — без карточки", c6.agent_contact_id is None)
check("G: …и владельцу «бот не ответил» (один раз)", len(NOTICES) == 1 and "Отвечать только знакомым" in NOTICES[0],
      NOTICES)

# H) вход из рекламы только по служебным полям — тоже клиент
J7 = "996705000007@s.whatsapp.net"
asyncio.run(feed(acc_c, item("Здравствуйте", jid=J7, ts=now, contextInfo={"entryPointConversionSource": "ctwa_ad",
                                                                           "entryPointConversionApp": "instagram"})))
c7 = chat_of(acc_c, J7)
check("H: ctwa_ad без карточки — клиент заведён и ушёл боту", c7.agent_contact_id is not None and str(c7.id) in DISPATCHED)

print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
