"""Голос: где утекали деньги (аудит 05.12.2026, владелец: «токены быстро расходуются»).

  - виджет: предел длины и тишины (websockets/widget_guard.py) — забытая вкладка не тарифицируется часами;
  - телефон: сторож по речи КЛИЕНТА (api/sip_gateway.watchdog_reason) — автоответчик / пустая линия;
  - кошелёк: параллельные разговоры одного владельца (websockets/wallet_meter.py), повтор списания;
  - бесплатные аккаунты: разговор пишется в историю строкой на 0 сом с ценой по тарифу;
  - голосовой помощник: платит тот баланс, которого хватает (кошелёк на 1 сом и 10 000 кредитов).

Часть 1 — без базы. Часть 2 — PostgreSQL при VOICE_COSTS_TEST_DATABASE_URL (база БУДЕТ ОЧИЩЕНА).
"""
import asyncio
import os
import sys
import time
from datetime import datetime, timedelta, timezone

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.insert(0, ROOT)
PG = os.environ.get("VOICE_COSTS_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", DATABASE_URL=PG or "postgresql://u:p@localhost/none",
                  PRODUCTION="true", OPENAI_API_KEY="k", JWT_SECRET_KEY="voice-costs-test-secret-0123456789")
import logging  # noqa: E402
logging.disable(logging.CRITICAL)

import backend.core.config  # noqa: E402,F401

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


from backend.services.call_transcript import CallTranscript  # noqa: E402
from backend.websockets import widget_guard as wg  # noqa: E402
from backend.websockets import wallet_meter as wm  # noqa: E402
from backend.services.wallet_service import cost_tyiyn  # noqa: E402

# ── 1. сторож виджета ──


class _FakeWS:
    def __init__(self):
        self.sent = []
        self.closed = None
        self.headers = {"user-agent": "test"}

    async def send_json(self, data):
        self.sent.append(data)

    async def send_text(self, data):
        self.sent.append(data)

    async def close(self, code=1000):
        self.closed = code


ws = _FakeWS()
g = wg.WidgetGuard(ws, "t")
check("обёртка отдаёт остальное настоящему сокету", g.headers == {"user-agent": "test"})
g.start = lambda: None  # без фоновой задачи: проверяем решение по времени вручную
g._started = time.monotonic()
g._transcript.last_activity_at = time.time()
check("только что начали — закрывать рано", g.reason_now() is None)
g._transcript.last_activity_at = time.time() - wg.WIDGET_IDLE_SECONDS - 1
check(f"{wg.WIDGET_IDLE_SECONDS} с никто не говорил → закрыть", g.reason_now() == "idle")
asyncio.run(g.send_json({"type": "transcript.delta", "role": "user", "delta": "Здравствуйте"}))
check("речь клиента в событиях хендлера сбрасывает тишину", g.reason_now() is None and ws.sent)
asyncio.run(g.send_text('{"type": "transcript.delta", "role": "assistant", "delta": "Добрый день"}'))
check("send_text тоже виден", time.time() - g._transcript.last_activity_at < 2)
g._started = time.monotonic() - wg.WIDGET_MAX_SECONDS - 1
check(f"дольше {wg.WIDGET_MAX_SECONDS // 60} мин → закрыть", g.reason_now() == "time")
check("пределы по умолчанию: 15 мин и 2 мин тишины", wg.WIDGET_MAX_SECONDS == 900 and wg.WIDGET_IDLE_SECONDS == 120)


async def watch_once():
    ws2 = _FakeWS()
    g2 = wg.WidgetGuard(ws2, "t2")
    saved = wg.CHECK_SEC
    wg.CHECK_SEC = 0.01
    try:
        g2.start()
        g2._transcript.last_activity_at = time.time() - wg.WIDGET_IDLE_SECONDS - 5
        await asyncio.sleep(0.1)
    finally:
        wg.CHECK_SEC = saved
        g2.stop()
    return ws2, g2


ws2, g2 = asyncio.run(watch_once())
check("сторож сам закрыл забытый разговор кодом 1000 (виджет не переподключается)",
      ws2.closed == 1000 and g2.closed_reason == "idle", (ws2.closed, g2.closed_reason))
check("виджет получил понятное сообщение", any(isinstance(m, dict) and m.get("error", {}).get("code") == "SESSION_IDLE"
                                               for m in ws2.sent))
src = open(os.path.join(ROOT, "backend/websockets/handler_eleven.py"), encoding="utf-8").read()
check("сторож включается только для виджета (не телефон)",
      'if not getattr(assistant, "telephony_mode", False):\n            guard = WidgetGuard(' in src)
check("упавший разговор всё равно списывается", "await meter.finish(getattr(log, \"session_id\", None)" in src)
check("сессия GPT-Live закрывается, если браузер отвалился до разговора",
      "await client._safe_close_ws()\n        raise" in src)
src_g = open(os.path.join(ROOT, "backend/websockets/handler_gemini_live.py"), encoding="utf-8").read()
check("сессия Gemini закрывается при сбое до разговора", "await _start_gemini_live(" in src_g
      and "await client.close()\n        except Exception:\n            pass\n        raise" in src_g)

# ── 2. сторож телефона по речи клиента ──
from backend.api import sip_gateway as sg  # noqa: E402

now = time.time()
tr = CallTranscript()
tr.started = tr.last_activity_at = tr.last_user_at = now - 50
tr.add("assistant", "Здравствуйте! Это салон…")   # агент говорит, собеседник молчит
r = sg.watchdog_reason(tr, now - 50, now, outbound=True)
check("исходящий: 45 с ни слова собеседника (автоответчик) → трубка", r and r[0] == "no_caller_speech", r)
check("входящий так не режем", sg.watchdog_reason(tr, now - 50, now, outbound=False) is None)
tr.on_event({"type": "transcript.delta", "role": "user", "delta": "Алло"})
check("собеседник сказал «Алло» — звонок идёт", sg.watchdog_reason(tr, now - 50, now, outbound=True) is None)
tr.last_user_at = now - 95
tr.last_activity_at = now - 1    # агент всё ещё говорит
r = sg.watchdog_reason(tr, now - 200, now)
check("клиент молчит 90 с, говорит только агент → трубка", r and r[0] == "caller_silent", r)
tr2 = CallTranscript()
tr2.on_event({"type": "input.transcription", "transcript": "Саламатсызбы"})
check("каскад: input.transcription — речь клиента", tr2.user_spoke)
tr3 = CallTranscript()
tr3.on_event({"type": "input.transcription", "delta": "сала"})
check("Gemini: промежуточный кусок речи клиента тоже считается", tr3.user_spoke)
tr4 = CallTranscript()
tr4.on_event({"type": "transcript.delta", "role": "assistant", "delta": "Здравствуйте"})
check("речь агента не считается речью клиента", not tr4.user_spoke)
check("прежние пределы на месте", sg.SIP_MAX_CALL_SECONDS == 1500 and sg.SIP_IDLE_HANGUP_SECONDS == 150)

# ── 3. кошелёк: параллельные разговоры одного владельца ──
wm._LIVE.clear()
a = wm.WalletMeter("u-par", "gpt_live", "as1", telephony=True, outbound=True)
b = wm.WalletMeter("u-par", "gpt_live", "as2", telephony=True, outbound=True)
for m in (a, b):
    m.free = False
    m.balance = cost_tyiyn("gpt_live", 180, True)  # денег на 3 минуты
    m.started_at = time.monotonic() - 120          # оба идут по 2 минуты
    wm._LIVE.setdefault("u-par", set()).add(m)
check("второй разговор вычитается из баланса первого", a.available() == a.balance - b.running_cost(),
      (a.available(), a.balance, b.running_cost()))
check("вместе они уже дороже баланса — сторож остановит", a.available() <= cost_tyiyn("gpt_live", 125, True))
a._leave(5000)
check("законченный разговор уменьшает стартовый баланс оставшихся", b.balance == cost_tyiyn("gpt_live", 180, True) - 5000
      and a not in wm._LIVE.get("u-par", set()))
b._leave(0)
check("последний разговор убирает владельца из учёта", "u-par" not in wm._LIVE)
c = wm.WalletMeter("u-stale", "gpt_live", "as3", telephony=True)
c.free, c.balance, c.started_at = False, 100, time.monotonic() - wm.STALE_SEC - 10
d = wm.WalletMeter("u-stale", "gpt_live", "as4", telephony=True)
d.free, d.balance, d.started_at = False, 100000, time.monotonic()
wm._LIVE["u-stale"] = {c, d}
check("незакрытый двухчасовой разговор не держит баланс остальных", d.others_cost() == 0)
wm._LIVE.clear()

calls = {"n": 0}


async def finish_with_retry():
    m = wm.WalletMeter("00000000-0000-0000-0000-000000000001", "gpt_live", "as5", telephony=False)
    m.free, m.balance, m.started_at = False, 100000, time.monotonic() - 30
    saved_retries, saved_thread = wm.CHARGE_RETRIES, asyncio.to_thread

    async def flaky(fn, *a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            raise RuntimeError("db down")
        return 123, 999
    wm.CHARGE_RETRIES = (0, 0)
    wm.asyncio.to_thread = flaky
    try:
        await m.finish("s1")
    finally:
        wm.CHARGE_RETRIES = saved_retries
        wm.asyncio.to_thread = saved_thread
    return m


m = asyncio.run(finish_with_retry())
check("сбой базы при списании — повтор, деньги не теряются", m.charged == 123 and calls["n"] == 3, (m.charged, calls))

if not PG:
    print("SKIP часть 2: VOICE_COSTS_TEST_DATABASE_URL не задан")
    print(f"ПРОВАЛОВ: {failures}")
    sys.exit(1 if failures else 0)

# ── часть 2: PostgreSQL ──
from sqlalchemy import text  # noqa: E402
from backend.db.session import engine, SessionLocal  # noqa: E402
from backend.models.base import Base  # noqa: E402
import backend.models  # noqa: E402,F401
from backend.models.user import User  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.wallet_transaction import WalletTransaction  # noqa: E402
from backend.services.wallet_service import WalletService  # noqa: E402
from backend.services import owner_voice as ov  # noqa: E402
from backend.websockets import handler_owner_voice as hov  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
db = SessionLocal()
admin = User(email="admin-costs@kg.kg", password_hash="x", email_verified=True, is_admin=True, wallet_balance=0)
owner = User(email="owner-costs@kg.kg", password_hash="x", email_verified=True, credits_balance=10000,
             wallet_balance=100, subscription_end_date=datetime.now(timezone.utc) + timedelta(days=20))
db.add_all([admin, owner])
db.flush()
agent = AgentConfig(user_id=owner.id, name="Помощник")
db.add(agent)
db.commit()

paid, bal = WalletService.charge_call(db, admin.id, engine="gpt_live", seconds=125, session_id="s-admin",
                                      assistant_id=None, channel="phone", outbound=True)
row = db.query(WalletTransaction).filter(WalletTransaction.user_id == admin.id).first()
check("бесплатный аккаунт: ничего не списано", paid == 0 and bal == 0)
check("…но разговор виден в истории: 0 сом, секунды и цена по тарифу",
      row is not None and row.amount == 0 and row.seconds == 125 and "по тарифу" in (row.note or ""),
      row and (row.amount, row.seconds, row.note))

db.refresh(owner)
check("помощник: кошелёк 1 сом и 10 000 кредитов — разговор не обрезан до минуты",
      hov._affordable_seconds(owner, 1200) == 1200, hov._affordable_seconds(owner, 1200))
charged = ov.charge_voice_minutes(db, owner, agent, 600)
db.refresh(owner)
check("…и платит кредитами, кошелёк не уходит в минус",
      owner.wallet_balance == 100 and owner.credits_balance == 10000 - charged, (owner.wallet_balance, owner.credits_balance))
owner.wallet_balance = 50000
db.commit()
db.refresh(owner)
charged = ov.charge_voice_minutes(db, owner, agent, 120)
db.refresh(owner)
check("денег в кошельке хватает — платит кошелёк, как раньше", owner.wallet_balance == 50000 - charged and charged > 0,
      (owner.wallet_balance, charged))
db.close()
print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
