"""Instagram: авто-принятие «Запросов на переписку» (03.12.2026).

Владелец: «кто пишет впервые, попадает в спам/запросы, агент не отвечает; перенёс в «Общие» — работает».
Composio видит только «Основные»/«Общие», поэтому бот молчал новым клиентам. Решение — вход в Instagram
владельца (instagrapi) и приём «Запросов» / «Скрытых запросов» раз в минуту
(backend/services/ig_requests_service.py, API /api/agent/instagram-requests, js/ig-requests.js).

Без сети и без настоящего Instagram: клиент instagrapi подменён (ig_requests_service.CLIENT_FACTORY),
база — SQLite в памяти. Проверяется:
  — шифрование сессии, пароль нигде не сохраняется;
  — вход без кода, с кодом 2FA (и неверным кодом), с «Это вы?» по почте, отмена, неверный пароль;
  — проверка «Запросов»: только личные диалоги, «Скрытые» — реже, лимит, обновлённые cookies,
    поллер Instagram переопрашивается сразу;
  — Instagram завершил вход → «войти заново» + сообщение владельцу; «подождите» → пауза, не выход;
  — без тарифа с ботом — не проверяем; API: вход, код, настройки, отключение;
  — подключение в app.py, кабинете Старта и Profi; если instagrapi установлен — у него нужные методы.
"""
import os
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sys, time, uuid
from datetime import datetime, timedelta, timezone

sys.path.insert(0, ROOT)
os.environ.update(HOST_URL="http://x", DATABASE_URL="sqlite://", PRODUCTION="false", OPENAI_API_KEY="k")

import backend.services  # noqa: F401
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.dialects.postgresql import JSONB, ARRAY


@compiles(JSONB, "sqlite")
def _jsonb_sqlite(_t, _c, **_kw):
    return "JSON"


@compiles(ARRAY, "sqlite")
def _array_sqlite(_t, _c, **_kw):
    return "JSON"


from backend.models.base import Base
from backend.models.user import User
from backend.models.agent_config import AgentConfig
from backend.models.agent_connector import AgentConnector
from backend.models.ig_requests import AgentIgRequestsAccount, IgRequestsStatus as St
from backend.services import ig_requests_service as svc
from backend.core import instagram_poller

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# файл, а не память: у потока входа и у теста — свои соединения, как с настоящей базой
# (в общей памяти StaticPool откат одной сессии стирал незакоммиченную запись другой)
import tempfile, atexit, shutil
_TMP = tempfile.mkdtemp(prefix="igreq-")
atexit.register(shutil.rmtree, _TMP, True)
engine = create_engine(f"sqlite:///{_TMP}/t.db", connect_args={"check_same_thread": False, "timeout": 15})
Base.metadata.create_all(engine, tables=[User.__table__, AgentConfig.__table__, AgentConnector.__table__,
                                         AgentIgRequestsAccount.__table__])
Session = sessionmaker(bind=engine)
svc._session = lambda: Session()
svc.CODE_POLL_SECONDS = 0.05
db = Session()


# ---------------------------------------------------------------- поддельный instagrapi
class TwoFactorRequired(Exception):
    pass


class BadPassword(Exception):
    pass


class LoginRequired(Exception):
    pass


class PleaseWaitFewMinutes(Exception):
    pass


class ChallengeRequired(Exception):
    pass


SCRIPT = {}
CLIENTS = []


class FakeClient:
    def __init__(self):
        self.settings = {}
        self.user_id = None
        self.calls = []
        self.challenge_code_handler = None
        self.change_password_handler = None
        CLIENTS.append(self)

    def login(self, username, password, relogin=False, verification_code=""):
        self.calls.append(("login", username, password, verification_code))
        SCRIPT.get("login", lambda *a: None)(self, username, password, verification_code)
        self.user_id = "4242"
        self.settings = {"authorization_data": {"ds_user_id": "4242", "sessionid": "SESSION-1"},
                         "cookies": {"sessionid": "SESSION-1"}, "uuids": {"uuid": "dev-1"}}
        return True

    def get_settings(self):
        return dict(self.settings)

    def set_settings(self, s):
        self.settings = dict(s)
        self.user_id = (s.get("authorization_data") or {}).get("ds_user_id")
        return True

    def private_request(self, endpoint, params=None, **kw):
        self.calls.append(("get", endpoint))
        fn = SCRIPT.get("inbox")
        if fn is None:
            return {"inbox": {"threads": []}}
        return fn(endpoint)

    def direct_pending_approve(self, tid):
        self.calls.append(("approve", tid))
        fn = SCRIPT.get("approve")
        if fn is not None:
            fn(tid)
        # после проверки Instagram обновил cookies — сервис должен их сохранить
        self.settings = dict(self.settings, cookies={"sessionid": "SESSION-2"})
        return True


svc.CLIENT_FACTORY = FakeClient


def wait_status(acc_id, statuses, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        s = Session()
        try:
            a = s.query(AgentIgRequestsAccount).filter(AgentIgRequestsAccount.id == acc_id).first()
            if a and a.status in statuses:
                return a.status
        finally:
            s.close()
        time.sleep(0.03)
    s = Session()
    try:
        a = s.query(AgentIgRequestsAccount).filter(AgentIgRequestsAccount.id == acc_id).first()
        return a.status if a else None
    finally:
        s.close()


def fresh(acc_id):
    s = Session()
    try:
        return s.query(AgentIgRequestsAccount).filter(AgentIgRequestsAccount.id == acc_id).first()
    finally:
        s.close()


def fresh_db():
    """Сессия теста без устаревших объектов (в API у каждого запроса своя сессия)."""
    db.expire_all()
    return db


def join_logins(timeout=5.0):
    for th in list(svc._LOGIN_THREADS.values()):
        th.join(timeout)


# ---------------------------------------------------------------- данные
USER = User(id=uuid.uuid4(), email=f"o{uuid.uuid4().hex[:6]}@x.kg", password_hash="h")
db.add(USER)
db.flush()
AGENT = AgentConfig(id=uuid.uuid4(), user_id=USER.id, name="Бот")
db.add(AGENT)
CON = AgentConnector(id=uuid.uuid4(), agent_config_id=AGENT.id, user_id=USER.id, toolkit="instagram",
                     status="connected", composio_user_id="cu")
db.add(CON)
db.commit()
User.has_agent_chat_access = lambda self: ACCESS["ok"]
ACCESS = {"ok": True}

# ---------------------------------------------------------------- 1. шифрование, имя аккаунта, ошибки
tok = svc.encrypt_settings({"cookies": {"sessionid": "abc"}})
check("сессия шифруется (в базе нет sessionid открытым текстом)", "abc" not in tok and tok.startswith("gAAAA"), tok[:12])
check("сессия расшифровывается", svc.decrypt_settings(tok) == {"cookies": {"sessionid": "abc"}})
os.environ["IG_SESSION_KEY"] = "другой ключ"
try:
    svc.decrypt_settings(tok)
    check("чужой ключ сессию не открывает", False)
except Exception:
    check("чужой ключ сессию не открывает", True)
os.environ.pop("IG_SESSION_KEY", None)

check("@Salon.Bishkek → salon.bishkek", svc.clean_username(" @Salon.Bishkek ") == "salon.bishkek")
check("ссылка на профиль → имя", svc.clean_username("https://www.instagram.com/voksy_ai/?hl=ru") == "voksy_ai")
check("мусор → пусто", svc.clean_username("моё имя") == "")

check("неверный пароль — понятно", "Неверный логин или пароль" in svc.human_error(BadPassword("x")))
check("проверка входа — «Это я» в приложении", "«Это я»" in svc.human_error(ChallengeRequired("x")))
check("подождите — понятно", "подождать" in svc.human_error(PleaseWaitFewMinutes("x")))
check("неизвестная ошибка — с текстом", svc.human_error(RuntimeError("boom")) == "Не удалось: boom")

# ---------------------------------------------------------------- 2. вход без кода
st = svc.state(fresh_db(), AGENT)
check("до входа: выключено, Instagram подключён", st["status"] == St.OFF and st["instagram_connected"] and st["available"], st)

PASSWORD = "Pa$$-секрет-777"
acc = svc.start_login(db, AGENT, "salon_bishkek", PASSWORD)
ACC_ID = acc.id
check("вход без кода → активен", wait_status(ACC_ID, {St.ACTIVE, St.ERROR}) == St.ACTIVE, fresh(ACC_ID).last_error)
join_logins()
a = fresh(ACC_ID)
check("сохранены настройки входа (sessionid внутри шифра)", svc.decrypt_settings(a.session_enc)["cookies"]["sessionid"] == "SESSION-1")
check("id аккаунта запомнен", a.ig_user_id == "4242")
dump = " ".join(str(getattr(a, c.name)) for c in AgentIgRequestsAccount.__table__.columns)
check("пароль НЕ хранится ни в одном поле", PASSWORD not in dump)
check("первая проверка — сразу", a.next_check_at is not None)
cl = CLIENTS[-1]
check("клиент получил свой обработчик кода (не input())", callable(cl.challenge_code_handler))

# ---------------------------------------------------------------- 3. вход с кодом 2FA (сначала неверный)
def login_2fa(self, u, p, code):
    if not code:
        raise TwoFactorRequired("need code")
    if code != "654321":
        raise TwoFactorRequired("bad code")
SCRIPT["login"] = login_2fa
svc.start_login(db, AGENT, "salon_bishkek", PASSWORD)
check("2FA → ждём код", wait_status(ACC_ID, {St.NEED_CODE}) == St.NEED_CODE)
st = svc.state(fresh_db(), AGENT)
check("кабинет видит, какой код нужен", st["code_kind"] == "2fa" and "код" in (st["code_hint"] or ""), st["code_hint"])
db.expire_all()
check("код принят в базу", svc.submit_code(db, svc.get_account(fresh_db(), AGENT.id), "111111"))
time.sleep(0.4)
st = svc.state(fresh_db(), AGENT)
check("неверный код → просим ещё раз", st["status"] == St.NEED_CODE and "не подошёл" in (st["code_hint"] or ""), st)
db.expire_all()
svc.submit_code(db, svc.get_account(fresh_db(), AGENT.id), "654321")
check("верный код → активен", wait_status(ACC_ID, {St.ACTIVE, St.ERROR}) == St.ACTIVE, fresh(ACC_ID).last_error)
join_logins()
logins = [c for c in CLIENTS[-1].calls if c[0] == "login"]
check("вход повторён с кодом", [c[3] for c in logins] == ["", "111111", "654321"], logins)
check("код после использования стёрт", fresh(ACC_ID).pending_code is None)

# ---------------------------------------------------------------- 4. «Это вы?» — код на почту
def login_challenge(self, u, p, code):
    got = self.challenge_code_handler(u, "EMAIL")
    if got != "222333":
        raise ChallengeRequired("no code")
SCRIPT["login"] = login_challenge
svc.start_login(db, AGENT, "salon_bishkek", PASSWORD)
check("проверка входа → ждём код с почты", wait_status(ACC_ID, {St.NEED_CODE}) == St.NEED_CODE)
check("подсказка про почту", "почту" in (svc.state(fresh_db(), AGENT)["code_hint"] or ""))
db.expire_all()
svc.submit_code(db, svc.get_account(fresh_db(), AGENT.id), "222333")
check("код с почты → активен", wait_status(ACC_ID, {St.ACTIVE, St.ERROR}) == St.ACTIVE, fresh(ACC_ID).last_error)
join_logins()

# ---------------------------------------------------------------- 5. отмена и неверный пароль
SCRIPT["login"] = login_2fa
svc.start_login(db, AGENT, "salon_bishkek", PASSWORD)
wait_status(ACC_ID, {St.NEED_CODE})
db.expire_all()
svc.disconnect(db, svc.get_account(fresh_db(), AGENT.id))
join_logins()
a = fresh(ACC_ID)
check("отключение во время входа: поток вышел, статус «выключено», сессия стёрта",
      a.status == St.OFF and a.session_enc is None, a.status)

def login_bad(self, u, p, code):
    raise BadPassword("The password you entered is incorrect")
SCRIPT["login"] = login_bad
svc.start_login(db, AGENT, "salon_bishkek", "wrong")
check("неверный пароль → ошибка", wait_status(ACC_ID, {St.ERROR, St.ACTIVE}) == St.ERROR)
join_logins()
check("текст ошибки для владельца", "Неверный логин или пароль" in (fresh(ACC_ID).last_error or ""))

# зависший вход (воркер перезапустили) — кабинет не висит вечно
a = svc.get_account(fresh_db(), AGENT.id)
a.status = St.LOGGING_IN
a.login_started_at = datetime.now(timezone.utc) - timedelta(minutes=30)
db.commit()
st = svc.state(fresh_db(), AGENT)
check("зависший вход → «начните заново»", st["status"] == St.ERROR and "Включить" in (st["last_error"] or ""), st)

# ---------------------------------------------------------------- 6. проверка «Запросов»
SCRIPT["login"] = lambda *a: None
svc.start_login(db, AGENT, "salon_bishkek", PASSWORD)
wait_status(ACC_ID, {St.ACTIVE})
join_logins()

def inbox(endpoint):
    if "pending_inbox" in endpoint:
        return {"inbox": {"threads": [
            {"thread_id": "340282366841710300949128100000000001", "users": [{"username": "aigerim_k"}]},
            {"thread_id": "340282366841710300949128100000000002", "is_group": True,
             "users": [{"username": "a"}, {"username": "b"}]},
            {"thread_id": "340282366841710300949128100000000003", "users": [{"username": "a"}, {"username": "b"}]},
        ]}}
    if "spam_inbox" in endpoint:
        return {"inbox": {"threads": [
            {"thread_id": "340282366841710300949128100000000009", "users": [{"username": "from_ads"}]},
        ]}}
    return {}
SCRIPT["inbox"] = inbox
DUE = []
instagram_poller.schedule_due = lambda cid, due: DUE.append((str(cid), due))
svc._LAST_HIDDEN.clear()
svc._DAY_COUNT.clear()

notices = svc.run_due()
cl = CLIENTS[-1]
approved = [c[1] for c in cl.calls if c[0] == "approve"]
check("приняты личные диалоги из «Запросов» и «Скрытых»",
      approved == ["340282366841710300949128100000000001", "340282366841710300949128100000000009"], approved)
check("группы не трогаем", "340282366841710300949128100000000002" not in approved
      and "340282366841710300949128100000000003" not in approved)
a = fresh(ACC_ID)
check("счётчик и список принятых", a.approved_total == 2 and [r["username"] for r in a.last_approved] == ["from_ads", "aigerim_k"],
      (a.approved_total, a.last_approved))
check("папка подписана", {r["folder"] for r in a.last_approved} == {"requests", "hidden"})
check("обновлённые cookies сохранены", svc.decrypt_settings(a.session_enc)["cookies"]["sessionid"] == "SESSION-2")
check("поллер Instagram переопрашивается сразу", DUE and DUE[-1][0] == str(CON.id), DUE)
check("следующая проверка — примерно через минуту",
      a.next_check_at is not None and 40 <= (svc._aware(a.next_check_at) - svc._aware(a.last_check_at)).total_seconds() <= 80)
check("сообщений владельцу нет", notices == [])

# повтор раньше срока — ничего; по сроку — «Скрытые» ещё рано
calls_before = len(cl.calls)
svc.run_due()
check("раньше срока не проверяем", len(CLIENTS[-1].calls) == calls_before or CLIENTS[-1] is cl)
a = svc.get_account(fresh_db(), AGENT.id)
a.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
db.commit()
svc.run_due()
cl2 = CLIENTS[-1]
gets = [c[1] for c in cl2.calls if c[0] == "get"]
check("через минуту — только «Запросы», «Скрытые» раз в 2 минуты", gets == ["direct_v2/pending_inbox/"], gets)

# «Скрытые» выключены владельцем
a = svc.get_account(fresh_db(), AGENT.id)
a.accept_hidden = False
a.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
db.commit()
svc._LAST_HIDDEN.clear()
svc.run_due()
gets = [c[1] for c in CLIENTS[-1].calls if c[0] == "get"]
check("«Скрытые» выключены — не смотрим", gets == ["direct_v2/pending_inbox/"], gets)
a = svc.get_account(fresh_db(), AGENT.id)
a.accept_hidden = True
db.commit()

# суточный предел
old_max = svc.DAILY_APPROVE_MAX
svc.DAILY_APPROVE_MAX = svc._approved_today(str(ACC_ID), datetime.now(timezone.utc)) + 1
a = svc.get_account(fresh_db(), AGENT.id)
a.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
db.commit()
svc._LAST_HIDDEN.clear()
svc.run_due()
approved = [c[1] for c in CLIENTS[-1].calls if c[0] == "approve"]
check("суточный предел соблюдён", len(approved) == 1, approved)
svc.DAILY_APPROVE_MAX = old_max

# без тарифа с ботом — не ходим в Instagram
ACCESS["ok"] = False
n_clients = len(CLIENTS)
a = svc.get_account(fresh_db(), AGENT.id)
a.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
db.commit()
svc.run_due()
a = fresh(ACC_ID)
check("нет тарифа — Instagram не трогаем, отложено на 30 мин",
      len(CLIENTS) == n_clients and (svc._aware(a.next_check_at) - datetime.now(timezone.utc)).total_seconds() > 1500)
ACCESS["ok"] = True

# ---------------------------------------------------------------- 7. сбои проверки
def inbox_wait(endpoint):
    raise PleaseWaitFewMinutes("Please wait a few minutes before you try again.")
SCRIPT["inbox"] = inbox_wait
a = svc.get_account(fresh_db(), AGENT.id)
a.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
db.commit()
notices = svc.run_due()
a = fresh(ACC_ID)
check("«подождите» → остаёмся включены, пауза ≥ 5 мин",
      a.status == St.ACTIVE and (svc._aware(a.next_check_at) - datetime.now(timezone.utc)).total_seconds() >= 290
      and notices == [], (a.status, a.next_check_at))
check("причина видна в кабинете", "подождать" in (a.last_error or ""))

def inbox_lost(endpoint):
    raise LoginRequired("login_required")
SCRIPT["inbox"] = inbox_lost
a = svc.get_account(fresh_db(), AGENT.id)
a.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
db.commit()
notices = svc.run_due()
a = fresh(ACC_ID)
check("Instagram завершил вход → «войти заново»", a.status == St.RELOGIN and a.next_check_at is None, a.status)
check("владельцу сообщение в Telegram", len(notices) == 1 and str(notices[0][0]) == str(AGENT.id)
      and "Войдите заново" in notices[0][1], notices)
n_clients = len(CLIENTS)
svc.run_due()
check("после выхода больше не проверяем", len(CLIENTS) == n_clients)

# сменили ключ шифрования на сервере — не крутим ошибку вечно, просим войти заново
a = svc.get_account(fresh_db(), AGENT.id)
a.status = St.ACTIVE
a.session_enc = "gAAAAAnot-a-valid-token"
a.next_check_at = datetime.now(timezone.utc) - timedelta(seconds=1)
db.commit()
notices = svc.run_due()
a = fresh(ACC_ID)
check("сломанный шифр сессии → «войти заново»", a.status == St.RELOGIN and "Войти заново" in (a.last_error or ""), (a.status, a.last_error))

# ---------------------------------------------------------------- 8. API
from fastapi import HTTPException
from backend.api import agent_ig_requests as api

SCRIPT["login"] = lambda *a: None
SCRIPT["inbox"] = inbox
db.expire_all()
st = api.get_state(agent_id=None, current_user=USER, db=db)
check("API: состояние", st["status"] == St.RELOGIN and st["username"] == "salon_bishkek", st["status"])
try:
    api.login(api.LoginRequest(username="моё имя", password="x"), agent_id=None, current_user=USER, db=db)
    check("API: кривое имя аккаунта — 400", False)
except HTTPException as e:
    check("API: кривое имя аккаунта — 400", e.status_code == 400, e.detail)
ACCESS["ok"] = False
try:
    api.login(api.LoginRequest(username="salon_bishkek", password="x"), agent_id=None, current_user=USER, db=db)
    check("API: без тарифа с ботом — 402", False)
except HTTPException as e:
    check("API: без тарифа с ботом — 402", e.status_code == 402, e.detail)
ACCESS["ok"] = True
st = api.login(api.LoginRequest(username="@Salon_Bishkek", password=PASSWORD), agent_id=None, current_user=USER, db=db)
check("API: вход запущен", st["status"] in (St.LOGGING_IN, St.ACTIVE), st["status"])
check("API: вход выполнен", wait_status(ACC_ID, {St.ACTIVE, St.ERROR}) == St.ACTIVE)
join_logins()
try:
    api.code(api.CodeRequest(code="123456"), agent_id=None, current_user=USER, db=db)
    check("API: код, когда его не ждём — 409", False)
except HTTPException as e:
    check("API: код, когда его не ждём — 409", e.status_code == 409)
try:
    api.code(api.CodeRequest(code="12"), agent_id=None, current_user=USER, db=db)
    check("API: короткий код — 400", False)
except HTTPException as e:
    check("API: короткий код — 400", e.status_code == 400)
db.expire_all()
st = api.save_settings(api.SettingsRequest(accept_hidden=False), agent_id=None, current_user=USER, db=db)
check("API: настройки", st["accept_hidden"] is False and st["accept_requests"] is True)
st = api.check_now(agent_id=None, current_user=USER, db=db)
check("API: «проверить сейчас» ставит срок", fresh(ACC_ID).next_check_at is not None)
st = api.disconnect(agent_id=None, current_user=USER, db=db)
a = fresh(ACC_ID)
check("API: отключить — вход стёрт", st["status"] == St.OFF and a.session_enc is None)
other = User(id=uuid.uuid4(), email=f"z{uuid.uuid4().hex[:6]}@x.kg", password_hash="h")
db.add(other)
db.commit()
try:
    api.get_state(agent_id=str(AGENT.id), current_user=other, db=db)
    check("API: чужой агент — 404", False)
except HTTPException as e:
    check("API: чужой агент — 404", e.status_code == 404)

# ---------------------------------------------------------------- 9. подключение в приложении и кабинете
app_src = open(os.path.join(ROOT, "app.py"), encoding="utf-8").read()
check("app.py: роутер /api/agent/instagram-requests", 'prefix="/api/agent/instagram-requests"' in app_src)
check("app.py: таблица при старте", "ensure_ig_requests_tables()  #" in app_src)
check("app.py: фоновый цикл в главном воркере", 'one(ig_requests_loop, "bg-ig-requests")' in app_src)
bot = open(os.path.join(ROOT, "backend/static/start/bot.js"), encoding="utf-8").read()
con = open(os.path.join(ROOT, "backend/static/agent/connectors.js"), encoding="utf-8").read()
check("Старт: строка под Instagram", "ig-requests-row" in bot and "VoksyIgRequests.mount" in bot)
check("Profi: строка под Instagram", "ig-requests-row" in con and "VoksyIgRequests.mount" in con)
for page in ("start-bot.html", "agent.html"):
    html = open(os.path.join(ROOT, "backend/static", page), encoding="utf-8").read()
    check(f"{page}: подключён js/ig-requests.js", "/static/js/ig-requests.js" in html)
req = open(os.path.join(ROOT, "requirements.txt"), encoding="utf-8").read()
check("requirements: instagrapi закреплён", "instagrapi==" in req)
from backend.services import team_service
rules = str(getattr(team_service, "STAFF_RULES", ""))
check("сотрудникам закрыто (нет правила)", "instagram-requests" not in rules)

# ---------------------------------------------------------------- 10. настоящая библиотека (если установлена)
try:
    import inspect
    from instagrapi import Client
    real = Client()
    sig = inspect.signature(real.login)
    check("instagrapi: login(verification_code=…)", "verification_code" in sig.parameters)
    for m in ("direct_pending_approve", "private_request", "get_settings", "set_settings", "set_proxy"):
        check(f"instagrapi: есть {m}", callable(getattr(real, m, None)))
    check("instagrapi: обработчик кода — атрибут клиента", hasattr(real, "challenge_code_handler"))
    import instagrapi.exceptions as ex
    for n in ("TwoFactorRequired", "BadPassword", "LoginRequired", "ChallengeRequired", "PleaseWaitFewMinutes"):
        check(f"instagrapi: исключение {n}", hasattr(ex, n))
except ImportError:
    print("SKIP часть 10: instagrapi не установлен")

print("\nOK" if not failures else f"\nFAILURES: {failures}")
sys.exit(1 if failures else 0)
