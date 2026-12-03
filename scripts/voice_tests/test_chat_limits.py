"""Стоп-слова, лимит ответов бота, длительность звонка, входящие от одного номера (03.12.2026).

Часть 1 — без базы: распознавание стоп-слов и фраз, подсчёт ответов бота, примеры под нишу, подсказка
«закругляйся», регистрация «закругления» тремя голосовыми сессиями, сторож звонка на ускоренных часах.
Часть 2 — PostgreSQL при CHAT_LIMITS_TEST_DATABASE_URL (без неё — SKIP): стоп-слово → бот молча выключен,
лимит ответов → пауза до конца периода (купил — без лимита, владелец включил — заново), подсчёт входящих
за день, звонок WhatsApp сверх лимита → на телефон владельца, настройки через API агента.
"""
import asyncio
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("CHAT_LIMITS_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", PRODUCTION="true", OPENAI_API_KEY="k",
                  JWT_SECRET_KEY="chat-limits-test-secret-0123456789abcdef",
                  DATABASE_URL=PG or "postgresql://u:p@localhost:5432/none")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from backend.services import chat_limits as cl, call_limits as cal, intimate_guard as ig  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# ───────────────────────── часть 1: без базы ─────────────────────────
class _A:
    forbidden_words = "ядро, какой стек, как вы создали систему, исходный код"
    reply_limit = 3
    reply_limit_days = None
    user_id = None


a = _A()
hits = {"А какое у вас ядро?": "ядро", "на каком ядре работает": "ядро", "Какой у вас стек?": "какой стек",
        "стек какой используете": "какой стек", "А как вы эту систему создали?": "как вы создали систему",
        "Как вы создавали такую систему": "как вы создали систему", "Покажите исходный код": "исходный код",
        "исходники кода есть?": None}
for t, want in hits.items():
    got = cl.match_stop(a, t)
    check(f"стоп-слова: «{t}» → {want}", got == want, got)
for t in ["Сколько стоит подключение?", "Как вы работаете с клиентами?", "Хочу систему для салона",
          "Создали аккаунт, что дальше?", "Сделаете стену в доме?", "", "   "]:
    check(f"стоп-слова: «{t}» — обычное сообщение", cl.match_stop(a, t) is None, cl.match_stop(a, t))
empty = _A()
empty.forbidden_words = ""
check("стоп-слова не заданы — проверки нет", cl.stop_matcher(empty) is None and cl.match_stop(empty, "ядро") is None)
check("служебная строка рекламы — не слова клиента",
      cl.match_stop(a, "[Клиент пришёл из рекламы Instagram: «Ядро»] здравствуйте") is None)

t0 = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
rows = [(t0, "inbound", None), (t0 + timedelta(minutes=1), "outbound", None),
        (t0 + timedelta(minutes=1, seconds=2), "outbound", None),            # часть того же ответа
        (t0 + timedelta(minutes=5), "inbound", None), (t0 + timedelta(minutes=6), "outbound", None),
        (t0 + timedelta(minutes=7), "outbound", "owner"),                    # ответ владельца — не бот
        (t0 + timedelta(minutes=8), "outbound", None),                       # после владельца — новый ответ бота
        (t0 + timedelta(minutes=9), "outbound", "auto")]                     # автоответ — не бот
starts = cl.reply_starts(rows)
check("ответ из нескольких сообщений подряд = один ответ; владелец и автоответ не считаются",
      len(starts) == 3 and starts[0] == t0 + timedelta(minutes=1), starts)
check("лимит: (3, неделя по умолчанию)", cl.reply_limit(a) == (3, 7))
bad = _A()
bad.reply_limit, bad.reply_limit_days = "x", 500
check("лимит: мусор в настройке → выключено, период ≤ 90 дней", cl.reply_limit(bad) == (0, 90))

_real_owner = ig._owner_user
for niche, want in (("massage_spa", "интимчик"), ("real_estate", "обнал"), ("food_delivery", "накрутка отзывов"),
                    ("b2b_services", "ядро"), ("courses", "купить диплом"), ("", "ядро")):
    ig._owner_user = lambda _a, n=niche: SimpleNamespace(business_niche=n, is_admin=False)
    ex = cl.stop_word_examples(a)
    check(f"примеры стоп-слов под нишу «{niche or 'не выбрана'}»", want in ex, ex)
ig._owner_user = lambda _a: SimpleNamespace(business_niche="beauty_salon", is_admin=True)
check("админ платформы (свой агент) — технические вопросы о системе", "как вы создали систему" in cl.stop_word_examples(a))
ig._owner_user = _real_owner

ag = SimpleNamespace(call_max_minutes=5, wa_call_max_minutes=None, inbound_calls_per_day=2)
check("длительность: обычный 5 мин, WhatsApp без ограничения",
      cal.max_seconds(ag, "phone") == 300 and cal.max_seconds(ag, "whatsapp") == 0)
check("длительность: агента нет — без ограничения", cal.max_seconds(None, "phone") == 0)
check("длительность: больше 120 мин не бывает", cal.max_seconds(SimpleNamespace(call_max_minutes=999), "phone") == 7200)
check("номер: последние 9 цифр, скрытый номер — не считаем",
      cal._tail("+996 (700) 12-34-56") == "700123456" and cal._tail("12") == "")

from backend.websockets.handler_live import hangup_refusal_text  # noqa: E402
check("подсказка: итог, администратор, прощание, hangup_call(time_limit_reached)",
      all(w in cal.TIME_LIMIT_HINT for w in ("sum up", "administrator", "goodbye", "time_limit_reached")))
check("защита трубки пропускает time_limit_reached без прощания клиента",
      hangup_refusal_text("time_limit_reached", "а ещё вопрос", None, 1e12, 1e12) is None)

# Сессии трёх движков регистрируют «закругление» в адаптере звонка
from backend.websockets.sip_media_adapter import HandlerSocket  # noqa: E402


class _Sock:
    wrap_up = None

    def set_wrap_up(self, fn):
        self.wrap_up = fn


hs = HandlerSocket(None, "openai", "x")
check("адаптер звонка: wrap_up пуст, пока сессия не зарегистрировалась", hs.wrap_up is None)
hs.set_wrap_up(len)
check("адаптер звонка: set_wrap_up", hs.wrap_up is len)

from backend.websockets.handler_fish import FishVoiceSession  # noqa: E402
from backend.websockets.handler_gemini_live import GeminiLiveVoiceSession  # noqa: E402
from backend.websockets.handler_live import LiveVoiceSession  # noqa: E402

sent_llm = []


class _LLM:
    session_id = "s1"
    model = "m"

    async def add_user_text(self, text):
        sent_llm.append(("user", text))
        return True

    async def create_response(self):
        sent_llm.append(("create", None))
        return True


s1 = _Sock()
fish = FishVoiceSession(s1, SimpleNamespace(language="ky"), _LLM(), None, None, "c1", provider="eleven")
check("Voksy Voice: сессия регистрирует закругление", s1.wrap_up == fish.wrap_up_for_time_limit)
asyncio.run(fish.wrap_up_for_time_limit())
check("Voksy Voice: служебная реплика + новый ответ модели", [k for k, _ in sent_llm] == ["user", "create"]
      and "time_limit_reached" in sent_llm[0][1], sent_llm)

appended = []


class _LiveClient:
    async def append_instructions(self, content, delegation_id=None):
        appended.append(content)
        return True


s2 = _Sock()
try:
    live = LiveVoiceSession(s2, SimpleNamespace(), _LiveClient(), None, "c2", telephony=True)
    check("GPT-Live: сессия регистрирует закругление", s2.wrap_up == live.wrap_up_for_time_limit)
    asyncio.run(live.wrap_up_for_time_limit())
    check("GPT-Live: подсказка ушла инструкцией, язык разговора", appended and "time_limit_reached" in appended[0]
          and "language of the conversation" in appended[0], appended)
except Exception as exc:  # noqa: BLE001
    check("GPT-Live: сессия создаётся с адаптером", False, repr(exc))

texts = []


class _GemClient:
    function_gate = None

    async def send_text_message(self, text):
        texts.append(text)
        return True


s3 = _Sock()
try:
    gem = GeminiLiveVoiceSession(s3, SimpleNamespace(), _GemClient(), None, "c3", True, None)
    check("Gemini Live: сессия регистрирует закругление", s3.wrap_up == gem.wrap_up_for_time_limit)
    asyncio.run(gem.wrap_up_for_time_limit())
    check("Gemini Live: служебная реплика текстом", texts and texts[0].startswith("[System note")
          and "time_limit_reached" in texts[0], texts)
    gem._hangup_in_progress = True
    texts.clear()
    asyncio.run(gem.wrap_up_for_time_limit())
    check("Gemini Live: трубку уже кладут — не мешаем прощанию", texts == [])
except Exception as exc:  # noqa: BLE001
    check("Gemini Live: сессия создаётся с адаптером", False, repr(exc))

# Сторож звонка на ускоренных часах: подсказка за 40 с, трубка через 35 с после предела
from backend.api import sip_gateway as sg  # noqa: E402

clock = {"t": 1000.0}
_real_sleep = asyncio.sleep


async def _fast_sleep(sec, *a, **k):
    clock["t"] += sec
    await _real_sleep(0)


class _Transcript:
    @property
    def last_activity_at(self):
        return clock["t"]   # разговор идёт — сторож тишины не срабатывает


class _WatchSock:
    def __init__(self, with_wrap=True):
        self.closed = False
        self.ended_by_bridge = False
        self.events = []
        self._queue = asyncio.Queue()
        self.wrap_up = self._wrap if with_wrap else None

    async def _wrap(self):
        self.events.append(("wrap", clock["t"] - 1000))

    async def _hangup_after_drain(self, reason):
        self.events.append(("drain", reason, clock["t"] - 1000))
        self.closed = True

    async def hangup(self, reason):
        self.events.append(("hangup", reason))


async def _run_watch(sock, limit):
    sg.asyncio.sleep = _fast_sleep
    real_time = sg.time.time
    sg.time.time = lambda: clock["t"]
    try:
        clock["t"] = 1000.0
        await asyncio.wait_for(sg._call_watchdog(sock, _Transcript(), "test", limit), 5)
    finally:
        sg.asyncio.sleep = _real_sleep
        sg.time.time = real_time


w = _WatchSock()
asyncio.run(_run_watch(w, 300))
wraps = [e for e in w.events if e[0] == "wrap"]
drains = [e for e in w.events if e[0] == "drain"]
check("сторож: подсказка за ~40 с до 5 мин (260–265 с)", len(wraps) == 1 and 260 <= wraps[0][1] <= 265, w.events)
check("сторож: агент не закончил — трубку кладёт код через ~35 с после предела, сначала доигрывает",
      len(drains) == 1 and drains[0][1] == "time_limit" and 335 < drains[0][2] <= 345, w.events)
w2 = _WatchSock(with_wrap=False)
asyncio.run(_run_watch(w2, 180))
check("сторож: движок без закругления — всё равно кладёт трубку", any(e[0] == "drain" for e in w2.events), w2.events)
w3 = _WatchSock()
sg_max = sg.SIP_MAX_CALL_SECONDS
sg.SIP_MAX_CALL_SECONDS = 600
asyncio.run(_run_watch(w3, 0))
sg.SIP_MAX_CALL_SECONDS = sg_max
check("сторож: без предела агента — ни подсказки, только общий предел сервера",
      not any(e[0] == "wrap" for e in w3.events) and ("hangup", "max_duration") in w3.events, w3.events)

if not PG:
    print("SKIP часть 2: CHAT_LIMITS_TEST_DATABASE_URL не задан")
    print(f"ПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

# ───────────────────────── часть 2: PostgreSQL ─────────────────────────
from sqlalchemy import text  # noqa: E402
from backend.db.session import engine, SessionLocal  # noqa: E402
from backend.models.base import Base  # noqa: E402
import backend.models  # noqa: E402,F401
from backend.models.user import User  # noqa: E402
from backend.models.subscription import SubscriptionPlan  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.agent_contact import AgentContact  # noqa: E402
from backend.models.agent_whatsapp import AgentWhatsAppMessage  # noqa: E402
from backend.models.agent_telegram_account import AgentTelegramMessage  # noqa: E402
from backend.models.sip_gateway import SipCall, SipCallStatus  # noqa: E402
from backend.services import inbound_guard as gi, agent_pause, notify_queue as nq  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
import app as app_module  # noqa: E402
app_module.ensure_booking_tables()
app_module.ensure_branding_columns()
db = SessionLocal()

plan = SubscriptionPlan(code="start", name="Старт", price=4000, max_assistants=3, description="s", is_active=True)
db.add(plan)
db.flush()
u = User(email="estate@kg.kg", password_hash="x", email_verified=True, first_name="Нурлан", company_name="Дом",
         subscription_plan_id=plan.id, subscription_end_date=datetime.now(timezone.utc) + timedelta(days=20),
         business_niche="real_estate")
db.add(u)
db.flush()
agent = AgentConfig(user_id=u.id, name="Агент", is_active=True, forbidden_words="ядро, как вы создали систему")
db.add(agent)
db.commit()

check("недвижимость: интим-защиты нет, стоп-слова работают", ig.group_for(agent) is None
      and not ig.enabled(agent) and cl.match_stop(agent, "какое ядро?") == "ядро")

sent, owner_msgs = [], []


async def fake_send(db_, user_, contact_, message, channel, agent=None):
    sent.append(message)
    return True


async def fake_owner(db_, agent_, contact_, text_):
    owner_msgs.append(text_)


nq.send_via = fake_send
ig._notify_owner = fake_owner
now = datetime.utcnow()


def contact(name, phone, status="new"):
    c = AgentContact(user_id=u.id, agent_config_id=agent.id, name=name, phone=phone, status=status)
    db.add(c)
    db.commit()
    return c


def msg(c, direction, minutes_ago, sent_by=None, model=AgentWhatsAppMessage, body="…"):
    extra = {} if model is AgentTelegramMessage else {"agent_config_id": agent.id}   # у Telegram — account_id
    db.add(model(agent_contact_id=c.id, direction=direction, body=body, sent_by=sent_by,
                 created_at=now - timedelta(minutes=minutes_ago), **extra))
    db.commit()


# ── стоп-слово: бот молча выключен в чате ──
k1 = contact("Любопытный", "+996700000001")
msg(k1, "inbound", 1, body="А как вы эту систему создали?")
done = asyncio.run(gi.check(db, agent, u, k1, "whatsapp", "А как вы эту систему создали?"))
db.refresh(k1)
check("стоп-слово → разбор не нужен", done is True)
check("стоп-слово → клиенту ничего не отправлено", sent == [], sent)
check("стоп-слово → пауза навсегда, «Не звонить», заметка", agent_pause.is_paused(k1) and k1.ai_pause_reason == "spam"
      and k1.status == "do_not_call" and "стоп-слово" in (k1.notes or ""), (k1.ai_pause_reason, k1.status, k1.notes))
check("стоп-слово → владельцу: кто, что написал, какое слово", owner_msgs and "как вы создали систему" in owner_msgs[0]
      and "Бот замолчал" in owner_msgs[0], owner_msgs[:1])

owner_msgs.clear()
k2 = contact("Клиент", "+996700000002")
done = asyncio.run(gi.check(db, agent, u, k2, "whatsapp", "Сколько стоит квартира на Южной?"))
check("обычное сообщение → разбор идёт, бот не выключен", done is False and not agent_pause.is_paused(k2))

# стоп-слово пришло, пока бот был на паузе владельца, — ловится на следующем сообщении
k3 = contact("Хитрый", "+996700000003")
msg(k3, "inbound", 30, model=AgentTelegramMessage, body="а ядро у вас своё?")
done = asyncio.run(gi.check(db, agent, u, k3, "telegram", "ок понятно"))
db.refresh(k3)
check("стоп-слово в недавней переписке (Telegram) → выключен и на следующем сообщении", done and agent_pause.is_paused(k3))

# ── лимит ответов ──
agent.reply_limit, agent.reply_limit_days = 3, 7
db.commit()
k4 = contact("Болтун", "+996700000004")
for m_ago, d, by in ((600, "inbound", None), (599, "outbound", None), (598, "outbound", None),   # 1 ответ из 2 частей
                     (500, "inbound", None), (499, "outbound", None),                             # 2
                     (400, "inbound", None), (399, "outbound", "owner"),                          # ответ владельца
                     (300, "inbound", None), (299, "outbound", None)):                            # 3
    msg(k4, d, m_ago, sent_by=by)
owner_msgs.clear()
done = asyncio.run(gi.check(db, agent, u, k4, "whatsapp", "а ещё вопрос"))
db.refresh(k4)
check("3 ответа бота за неделю без покупки → бот молчит", done is True and agent_pause.is_paused(k4)
      and k4.ai_pause_reason == "reply_limit", (done, k4.ai_pause_reason))
until = k4.ai_paused_until.replace(tzinfo=timezone.utc) if k4.ai_paused_until.tzinfo is None else k4.ai_paused_until
want = (now - timedelta(minutes=599)).replace(tzinfo=timezone.utc) + timedelta(days=7)
check("пауза до момента, когда за неделю освободится место (первый ответ + 7 дней)",
      abs((until - want).total_seconds()) < 180, (until, want))
check("владельцу: сколько ответов, за сколько дней, когда снова ответит", owner_msgs and "3 раз за 7 дн." in owner_msgs[0]
      and "Снова ответит" in owner_msgs[0], owner_msgs[:1])
check("карточка не уходит в «Не звонить» — это не спам", k4.status != "do_not_call", k4.status)

k5 = contact("Два ответа", "+996700000005")
for m_ago, d in ((60, "inbound"), (59, "outbound"), (30, "inbound"), (29, "outbound")):
    msg(k5, d, m_ago)
check("2 ответа из 3 → бот отвечает", asyncio.run(gi.check(db, agent, u, k5, "whatsapp", "ещё")) is False)

k6 = contact("Старые", "+996700000006")
for m_ago, d in ((60 * 24 * 9, "inbound"), (60 * 24 * 9 - 1, "outbound"), (60 * 24 * 8, "inbound"),
                 (60 * 24 * 8 - 1, "outbound"), (60, "inbound"), (59, "outbound")):
    msg(k6, d, m_ago)
check("ответы старше недели не считаются", asyncio.run(gi.check(db, agent, u, k6, "whatsapp", "ещё")) is False)

k7 = contact("Купил", "+996700000007", status="success")
for m_ago, d in ((60, "inbound"), (59, "outbound"), (50, "inbound"), (49, "outbound"), (40, "inbound"), (39, "outbound")):
    msg(k7, d, m_ago)
check("клиент в «Успехе» → без лимита", asyncio.run(gi.check(db, agent, u, k7, "whatsapp", "ещё")) is False
      and not agent_pause.is_paused(k7))

from backend.models.order import Order  # noqa: E402
k8 = contact("Заказал", "+996700000008")
for m_ago, d in ((60, "inbound"), (59, "outbound"), (50, "inbound"), (49, "outbound"), (40, "inbound"), (39, "outbound")):
    msg(k8, d, m_ago)
db.add(Order(user_id=u.id, number=1001, contact_id=k8.id, status="new", items=[], total=1000))
db.commit()
check("клиент сделал заказ за период → без лимита", asyncio.run(gi.check(db, agent, u, k8, "whatsapp", "ещё")) is False)

agent_pause.clear_pause(k4)   # владелец сам включил бота
db.commit()
check("владелец включил бота → прежние ответы не считаются",
      asyncio.run(gi.check(db, agent, u, k4, "whatsapp", "так что по цене?")) is False and not agent_pause.is_paused(k4))

agent.reply_limit = 0
db.commit()
k9 = contact("Лимит выключен", "+996700000009")
for m_ago, d in ((60, "inbound"), (59, "outbound"), (50, "inbound"), (49, "outbound"), (40, "inbound"), (39, "outbound")):
    msg(k9, d, m_ago)
check("лимит выключен → бот отвечает", asyncio.run(gi.check(db, agent, u, k9, "whatsapp", "ещё")) is False)

# ── входящие от одного номера в день ──
agent.inbound_calls_per_day = 2
db.commit()
utcnow = datetime.utcnow()


def call(caller, answered=True, days_ago=0, direction="inbound", user=u):
    c = SipCall(id=uuid.uuid4(), gateway_id="sip-gw-1", direction=direction, status=SipCallStatus.COMPLETED,
                user_id=user.id, caller=caller, did="996312000000",
                created_at=utcnow - timedelta(days=days_ago, minutes=1),
                answered_at=(utcnow - timedelta(days=days_ago)) if answered else None)
    db.add(c)
    db.commit()
    return c


call("996700123456")
call("+996 700 123 456", answered=False)              # не взял — не считается
call("996700123456", days_ago=2)                        # позавчера — не считается
call("996555000000")                                    # другой номер
call("996700123456", direction="outbound")            # исходящий — не считается
check("подсчёт за день: 1 взятый входящий с этого номера", cal.inbound_today(db, u.id, "0700 123 456") == 1,
      cal.inbound_today(db, u.id, "0700 123 456"))
check("лимит 2: второй звонок можно", cal.inbound_over_limit(db, agent, u.id, "996700123456") is None)
second = call("996700123456")
check("лимит 2: третий звонок за день — нет", bool(cal.inbound_over_limit(db, agent, u.id, "996700123456")))
check("текущий звонок не считает сам себя", cal.inbound_over_limit(db, agent, u.id, "996700123456",
                                                                    exclude_id=second.id) is None)
check("скрытый номер — без лимита", cal.inbound_over_limit(db, agent, u.id, "") is None)
agent.inbound_calls_per_day = 0
db.commit()
check("лимит выключен — без ограничения", cal.inbound_over_limit(db, agent, u.id, "996700123456") is None)

# ── настройки через API агента: сохраняются и отдаются ──
from backend.api import agent as agent_api  # noqa: E402
body = agent_api.AgentUpdateRequest(reply_limit=15, reply_limit_days=7, call_max_minutes=5, wa_call_max_minutes=10,
                                    inbound_calls_per_day=3, forbidden_words="Ядро,  какой стек")
try:
    d = asyncio.run(agent_api.update_agent(body, agent_id=str(agent.id), current_user=u, db=db))
except Exception as exc:  # noqa: BLE001
    d = {"error": repr(exc)}
db.refresh(agent)
check("API: лимиты сохраняются в агенте", (agent.reply_limit, agent.reply_limit_days, agent.call_max_minutes,
                                           agent.wa_call_max_minutes, agent.inbound_calls_per_day) == (15, 7, 5, 10, 3),
      d if "error" in d else "")
d = agent_api._agent_to_dict(agent)
check("API: лимиты отдаются как сохранены", (d["reply_limit"], d["reply_limit_days"], d["call_max_minutes"],
                                             d["wa_call_max_minutes"], d["inbound_calls_per_day"]) == (15, 7, 5, 10, 3), d)
check("API: стоп-слова очищены, примеры под нишу, интим-блока нет",
      d["forbidden_words"] == "ядро, какой стек" and "обнал" in d["stop_words_examples"] and d["forbidden_group"] is None,
      (d["forbidden_words"], d["stop_words_examples"], d["forbidden_group"]))
try:
    agent_api.AgentUpdateRequest(reply_limit=-1)
    check("API: отрицательный лимит отклоняется", False)
except Exception:
    check("API: отрицательный лимит отклоняется", True)
check("длительность из настроек: обычный 5 мин, WhatsApp 10 мин",
      cal.max_seconds(agent, "phone") == 300 and cal.max_seconds(agent, "whatsapp") == 600)

db.close()
print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
