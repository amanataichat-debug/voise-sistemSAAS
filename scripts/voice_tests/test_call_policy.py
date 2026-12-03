"""Агент звонит только один раз, интим-намёки, «не пишите мне», чужой номер (03.12.2026, салон Тай Сабай).

Часть 1 — без базы: распознавание просьб клиента, запретных слов, «я не Алина», тексты.
Часть 2 — PostgreSQL при CALL_POLICY_TEST_DATABASE_URL (без неё — SKIP): настройка агента, отказы инструментов
звонка, планировщик, автоповтор, «прогрев», интим → отказ + пауза + отмена записи, «не пишите мне» → очередь
молчит, чужой номер → извинение и стоп автоматике, имя в сообщении группе, журнал записи с другим номером.
"""
import asyncio
import json
import os
import sys
from datetime import datetime, time, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, ROOT)
PG = os.environ.get("CALL_POLICY_TEST_DATABASE_URL")
os.environ.update(HOST_URL="https://t.voksyai.online", PRODUCTION="true", OPENAI_API_KEY="k",
                  JWT_SECRET_KEY="call-policy-test-secret-0123456789abcdef",
                  DATABASE_URL=PG or "postgresql://u:p@localhost:5432/none")
import logging  # noqa: E402
from types import SimpleNamespace  # noqa: E402
logging.disable(logging.CRITICAL)
import warnings  # noqa: E402
warnings.filterwarnings("ignore")

import backend.core.config  # noqa: E402,F401
from backend.services import call_policy as cp, intimate_guard as ig, inbound_guard as gi  # noqa: E402

failures = 0


def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1


# ───────────────────────── часть 1 ─────────────────────────
stops = {
    "Не пишите мне пожалуйста": "all", "Не звоните мне": "calls", "Больше не звоните": "calls",
    "Не беспокойте": "all", "Чалбаңыз": "calls", "Жазбаңыз мага": "all", "Хватит писать": "all",
    "не надо мне звонить, напишите": "calls",
    "Не звоните сейчас, я на работе": None, "Почему не пишите?": None, "Сегодня я не смогу приехать": None,
    "не пишите в телеграм, пишите в ватсап": None, "Ни о чем мы не договаривались": None, "Нет": None,
}
for t, want in stops.items():
    check(f"просьба клиента: «{t}» → {want}", cp.detect_stop(t) == want, cp.detect_stop(t))


class _Agent:
    intimate_guard = True
    forbidden_words = "девочки, без белья"
    user_id = None
    call_initiative = None
    niche = "massage_spa"


# Группа слов — по нише владельца (в тесте без базы ниша — поле агента)
_real_owner_user = ig._owner_user
ig._owner_user = lambda a: SimpleNamespace(business_niche=getattr(a, "niche", ""), subscription_plan_rel=None)

# Свои слова владельца («девочки, без белья» у _Agent) — с 03.12.2026 стоп-слова (chat_limits), не интим-отказ
hits = ["Возбуждение болуп кетсекчи", "массаж с продолжением есть?", "Хочу интим", "body to body есть?",
        "Эротический массаж", "happy end", "тантра массаж", "жыныстык"]
clean = ["Сколько стоит массаж всего тела?", "сексен сом", "Нужно раздеваться?", "кызым такси минет", "Есть девочки?",
         "[Клиент пришёл из рекламы Instagram: «Интим»] здравствуйте", "Ии\nНегизи айтам да", "Комбо 4 в 1"]
for t in hits:
    check(f"интим: «{t}» — сработало", bool(ig.match(_Agent(), t)), ig.match(_Agent(), t))
for t in clean:
    check(f"интим: «{t}» — не срабатывает", not ig.match(_Agent(), t), ig.match(_Agent(), t))
off = _Agent()
off.intimate_guard = False
check("интим: защита выключена — ничего", ig.match(off, "интим") is None)

# 03.12.2026, владелец: «раздеваются ли мастера / массажистки» — сразу блок кодом; вопрос о себе, мастер-женщина,
# своё бельё, пара с женой, «придём с девочками» — не блок (на «с девочками» модель уточняет).
plain = _Agent()
plain.forbidden_words = ""
staff_hits = ["А массажистки раздеваются?", "раздеваются ли мастера?", "Раздеваются ли у вас мастера",
              "Мастер голая работает?", "Массажист разденется?", "Мастерлер чечинишеби?", "мастер чечинеби",
              "Массажистки топлес?", "Мастер работает в белье?", "голые массажистки есть?", "Мастера тоже раздеваются?",
              "массажистки работают без одежды?"]
staff_clean = ["Мне раздеваться перед мастером?", "Мастер попросит раздеться?", "Я раздеваюсь, а мастер выходит?",
               "Мастер выходит пока клиент раздевается?", "Мастер, клиент раздевается полностью?",
               "Пока клиент раздевается, мастер выходит?", "Массаж голыми руками?", "Можно мастера женщину?",
               "Своё бельё брать?", "Мы с женой хотим парный массаж", "Можно прийти с девочками?",
               "Приду с девушкой, нам на двоих", "Мастер увидит меня раздетой?", "Массажист увидит, что я голая?",
               "Мен чечингенде мастер чыгып кетеби?", "Чечинишим керекпи?", "Мастер выйдет пока она раздевается",
               "Мастер-класс по маникюру"]
for t in staff_hits:
    check(f"мастера раздеваются: «{t}» — блок", bool(ig.match(plain, t)), ig.match(plain, t))
for t in staff_clean:
    check(f"обычный вопрос: «{t}» — не блок", not ig.match(plain, t), ig.match(plain, t))

# Группа по нише: недвижимости и магазину защита не нужна (блока в настройках нет), салону красоты —
# без «интим» (депиляция интимной зоны) и по умолчанию выключена
estate = _Agent()
estate.niche = "real_estate"
check("недвижимость: группы нет, блок скрыт", ig.group_for(estate) is None and ig.group_info(estate) is None)
check("недвижимость: даже с галочкой «интим» не закрывает", ig.match(estate, "интим") is None)
nails = _Agent()
nails.niche, nails.intimate_guard = "nails", None
check("ногти: группа beauty, по умолчанию выключено", ig.group_for(nails) == "beauty" and not ig.enabled(nails))
nails.intimate_guard = True
check("ногти: «депиляция интимной зоны» — не намёк", ig.match(nails, "Депиляция интимной зоны есть?") is None)
check("ногти: «мастер раздевается?» — намёк", bool(ig.match(nails, "Мастер раздевается?")))
spa = _Agent()
spa.intimate_guard = None
check("массаж и СПА: включено по умолчанию, подпись про умолчание",
      ig.enabled(spa) and ig.group_info(spa)["key"] == "massage" and "по умолчанию" in ig.group_info(spa)["default_note"])
check("список в подписи — с вопросом про мастеров", "раздеваются ли мастера" in ig.group_info(spa)["list"])
check("свои слова: чистка, без повторов", ig.clean_words("Девочки,  девочки\nбез белья;ок") == "девочки, без белья")
check("отказ по-кыргызски, если клиент пишет по-кыргызски", ig._lang("Возбуждение болуп кетсекчи") == "ky")

check("чужой номер: «Здравствуйте я не Алина»", gi.detect_wrong_number("Здравствуйте я не Алина", ["Алина"]))
check("чужой номер: «вы ошиблись номером»", gi.detect_wrong_number("Вы ошиблись номером", []))
check("чужой номер: «я у вас не была»", gi.detect_wrong_number("я у вас не была никогда", []))
check("не чужой: «я не смогу прийти»", not gi.detect_wrong_number("Я не смогу прийти", ["Алина"]))

from backend.services import call_warmup, chat_conscience  # noqa: E402
check("прогрев без «как договаривались»", "договаривались" not in call_warmup.WARMUP_TEMPLATE, call_warmup.WARMUP_TEMPLATE)
line = chat_conscience.call_ability_line(False, cp.REASON_SILENCE_ONLY)
check("разбор переписки: «по своему решению не звонишь, по просьбе клиента — один звонок»", "НЕ звонишь" in line
      and "САМ попросил" in line and "назвал время" in line and "просто жди" in line and "демо" not in line, line)

# 03.12.2026: просьба клиента о звонке — по словам клиента (и нашей реплике перед ними)
_turns = [
    ("Позвоните через 2 часа", "", "asked", "через 2 часа"),
    ("позвоните через два часа", "", "asked", "через два часа"),
    ("эки сааттан кийин чалыңыз", "", "asked", "эки сааттан кийин"),
    ("саат бештерде чалыңыз", "", "asked", "саат бештерде"),
    ("Сейчас занят, позвоните в 6", "", "asked", "в 6"),
    ("Через час", "Когда вам удобно, чтобы я перезвонил?", "asked", "Через час"),
    ("Да", "Давайте созвонимся на 2 минуты?", "asked", None),
    ("ок, звоните", "", "asked", None),
    ("Давайте я попозже", "", "later", None),
    ("Хорошо, я подумаю", "", "later", None),
    ("Позвоните попозже", "", "later", None),
    ("Давайте я сам позвоню", "", "self_contact", None),
    ("Напишу вам сама", "", "self_contact", None),
    ("кийин өзүм чалам", "", "self_contact", None),
    ("Да", "Вам рассказать подробнее?", None, None),
    ("Да, давайте", "Наш агент принимает звонки 24/7. Подключить вам?", None, None),
    ("не звоните мне", "", None, None),
    ("Сколько стоит?", "", None, None),
]
for _c, _b, _want, _time in _turns:
    _r = chat_conscience.call_turn(_c, _b)
    _got = next((k for k in ("asked", "later", "self_contact") if _r[k]), None)
    check(f"слова клиента «{_c}» → {_want or 'не про звонок'}", _got == _want and (_time is None or _r["time"] == _time), _r)
_tr = ("Агент: Здравствуйте, это салон\nКлиент: Алло, я сейчас за рулём\nАгент: Когда вам перезвонить?\n"
       "Клиент: Через два часа\nАгент: Хорошо, до свидания\nКлиент: До свидания")
check("стенограмма: «перезвоните через два часа» → просьба о звонке",
      chat_conscience.call_request_in_transcript(_tr)["asked"])
check("стенограмма: «я сам вам позвоню» → ждём",
      not chat_conscience.call_request_in_transcript("Агент: Добрый день\nКлиент: давайте я сам вам позвоню\nАгент: Хорошо")["asked"])
_old = SimpleNamespace(direction="inbound", body="Позвоните через час", created_at=datetime.utcnow() - timedelta(hours=20))
check("переписка: просьба суточной давности уже не считается", not chat_conscience.call_request([_old])["asked"])
a2 = _Agent()
check("режим по умолчанию — agent", cp.mode_of(a2) == "agent" and not cp.silence_only(a2))
a2.call_initiative = "silence_only"
check("silence_only распознан", cp.silence_only(a2))

# 03.12.2026, Анри: «агент сам звонит один раз» — правила переписки платформы без «предложи, что позвонишь сам»
# и «подробности — на звонке» (звонка нет — консультирует текстом)
_rule = ("   - ЦЕНА: … Нет цены в базе знаний — так и скажи одной строкой и предложи созвон.\n"
         "   - КОРОТКО: 1–3 короткие строки. Не объясняй всё текстом, не перечисляй\n"
         "     возможности списком. Подробности — на звонке\n"
         "     или по ссылке.\n"
         "   - НЕ ХВАЛИ клиента.\n"
         "   - ЗВОНОК КЛИЕНТУ: прежде чем предлагать разговор по телефону, вызови\n"
         "     check_phone_operator … позвони туда.\n"
         "   - Новому клиенту представься одной короткой строкой.")
a2.silence_call_minutes = 30
_new = chat_conscience.silence_only_rules(_rule, a2)
check("один звонок: правила переписки — объясняет сам, без «подробности — на звонке» и «предложи созвон»",
      "Подробности — на звонке" not in _new and "объясни сам здесь" in _new and "предложи созвон" not in _new
      and "НЕ ХВАЛИ" in _new and "Новому клиенту" in _new, _new)
check("один звонок: вместо «ЗВОНОК КЛИЕНТУ» — сам не звонишь, номер компании, система позвонит один раз",
      "ЗВОНОК КЛИЕНТУ" not in _new and "по своему решению ты клиенту не звонишь" in _new
      and "система сама позвонит ему один раз" in _new and "назвал время" in _new and "Я сам позвоню" in _new, _new)
a2.silence_call_minutes = 0
check("один звонок без «клиент замолчал» — про звонок системы не пишем",
      "система сама позвонит" not in chat_conscience.silence_only_rules(_rule, a2))
check("правил нет — текст без изменений", chat_conscience.silence_only_rules("   - НЕ ХВАЛИ.\n", a2) == "   - НЕ ХВАЛИ.\n")

from backend.services import sales_funnel as _sf  # noqa: E402
import json as _json  # noqa: E402
_st = [{"key": "new", "label": "Новый"}, {"key": "active", "label": "В работе"},
       {"key": "nedozvon", "label": "Не ответили", "kind": "lost"}, {"key": "success", "label": "Успех", "kind": "won"}]
check("этап «Не ответили» находится по названию", _sf.no_answer_stage_key(SimpleNamespace(pipeline_stages=_json.dumps(_st))) == "nedozvon")
check("стандартная воронка — этапа «Не ответили» нет", _sf.no_answer_stage_key(SimpleNamespace(pipeline_stages=None)) is None)
ig._owner_user = _real_owner_user   # дальше — настоящий владелец из базы

if not PG:
    print("SKIP часть 2: CALL_POLICY_TEST_DATABASE_URL не задан")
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
from backend.models.agent_knowledge import AgentKnowledgeEntry  # noqa: E402
from backend.models.agent_whatsapp import AgentWhatsAppMessage  # noqa: E402
from backend.models.automation import NotificationQueue  # noqa: E402

from backend.models.task import Task, TaskStatus  # noqa: E402
from backend.services import booking_service as bs, notify_queue as nq, agent_pause  # noqa: E402

with engine.begin() as conn:
    conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public;"))
Base.metadata.create_all(engine)
import app as app_module  # noqa: E402
app_module.ensure_booking_tables()
app_module.ensure_branding_columns()
db = SessionLocal()
B = bs.BISHKEK

plan = SubscriptionPlan(code="profi", name="Profi", price=5990, max_assistants=3, description="p", is_active=True)
db.add(plan)
db.flush()
u = User(email="spa2@kg.kg", password_hash="x", email_verified=True, first_name="Тай", company_name="Тай Сабай",
         subscription_plan_id=plan.id, subscription_end_date=datetime.now(timezone.utc) + timedelta(days=20),
         business_niche="massage_spa", business_profile={"modules": {"booking": True}})
db.add(u)
db.flush()
agent = AgentConfig(user_id=u.id, name="Администратор", silence_call_minutes=30, call_window_enabled=False,
                    call_initiative="silence_only", is_active=True)
db.add(agent)
db.flush()
svc = AgentKnowledgeEntry(user_id=u.id, agent_config_id=agent.id, kind="product", title="Тайский массаж", body="",
                          price=2500, duration_min=60)
db.add(svc)
db.commit()
master = bs.ensure_resources(db, u)[0]
master.schedule = {d: [["09:00", "23:00"]] for d in bs.DAYS}
db.commit()
check("массаж и СПА: защита от интима включена сама", ig.enabled(agent))

sent, owner_msgs = [], []


async def fake_send(db_, user_, contact_, message, channel, agent=None):
    sent.append((str(contact_.id), channel, message))
    return True


async def fake_owner(db_, agent_, contact_, text_):
    owner_msgs.append(text_)


nq.send_via = fake_send
ig._notify_owner = fake_owner
now = datetime.utcnow()


def contact(name, phone):
    c = AgentContact(user_id=u.id, agent_config_id=agent.id, name=name, phone=phone, status="new")
    db.add(c)
    db.commit()
    return c


def wa(c, direction, body, minutes_ago, sent_by=None):
    db.add(AgentWhatsAppMessage(agent_config_id=agent.id, agent_contact_id=c.id, direction=direction, body=body,
                                sent_by=sent_by, created_at=now - timedelta(minutes=minutes_ago)))
    db.commit()


def book(c, days, hm, name=None, phone=None, source="bot"):
    st = datetime.combine((datetime.now(B) + timedelta(days=days)).date(), time.fromisoformat(hm), B)
    b = bs.create_booking(db, u, start=st.isoformat(), service_id=svc.id, resource_id=master.id,
                          client_name=name or c.name, client_phone=phone, contact_id=c.id, source=source)
    db.commit()
    return b


# ── интим: отказ, пауза навсегда, «Не звонить», отмена записи, владельцу ──
el = contact("Эламан", "+996755073730")
b_el = book(el, 2, "19:00")
wa(el, "inbound", "Возбуждение болуп кетсекчи", 40)
done = asyncio.run(gi.check(db, agent, u, el, "whatsapp", "Возбуждение болуп кетсекчи"))
db.refresh(el)
db.refresh(b_el)
check("интим-намёк → разбор не нужен", done is True)
check("клиенту — один отказ по-кыргызски", len(sent) == 1 and "Интим кызмат жок" in sent[0][2], sent)
check("бот выключен в чате навсегда, карточка «Не звонить»", agent_pause.is_paused(el)
      and el.ai_pause_reason == "spam" and el.status == "do_not_call", (el.ai_pause_reason, el.status))
check("будущая запись отменена", b_el.status == "cancelled", b_el.status)
check("владельцу: кто, что написал, какие записи отменены", owner_msgs and "Возбуждение" in owner_msgs[0]
      and "Отменили его записи" in owner_msgs[0], owner_msgs[:1])

# намёк пришёл, пока отвечал администратор (бот на паузе), потом «Ии / Негизи айтам да»
sent.clear()
owner_msgs.clear()
el2 = contact("Эламан 2", "+996755000001")
wa(el2, "inbound", "Возбуждение болуп кетсекчи", 35)
wa(el2, "outbound", "Биз кесипкөй массаж салону…", 33, sent_by="owner")
done = asyncio.run(gi.check(db, agent, u, el2, "whatsapp", "Ии\nНегизи айтам да"))
db.refresh(el2)
check("намёк в недавней переписке → чат закрыт и на следующем сообщении", done and agent_pause.is_paused(el2), sent)

# владелец сам включил бота после блокировки — старые сообщения больше не закрывают чат
agent_pause.clear_pause(el2)
db.commit()
done = asyncio.run(gi.check(db, agent, u, el2, "whatsapp", "Хорошо, запишите на массаж спины"))
check("владелец включил бота — старый намёк не считается", done is False and not agent_pause.is_paused(el2))

# модель тоже может закрыть чат (block_spam_contact intimate) — тот же путь
from backend.services import agent_tools  # noqa: E402
sent.clear()
el3 = contact("Нурбек", "+996755000002")
b_el3 = book(el3, 3, "20:00")
res = asyncio.run(agent_tools.fn_block_spam_contact({"agent_contact_id": str(el3.id), "reason": "intimate",
                                                     "detail": "есть девочки для отдыха?", "channel": "whatsapp"},
                                                    str(u.id), agent, db))
db.refresh(b_el3)
check("модель: block_spam_contact(intimate) → отказ, запись отменена", res.get("ok") and b_el3.status == "cancelled"
      and sent and "Интимных услуг у нас нет" in sent[-1][2], (res, sent[-1:]))

# ── агент звонит сам только один раз: инструменты звонка, планировщик, повтор, прогрев ──
ka = contact("Карина", "+996772398742")
ctx = {"surface": "postcall", "current_contact_id": str(ka.id), "user": u, "user_id": str(u.id),
       "agent_config_id": str(agent.id), "agent_config": agent, "call_direction": "whatsapp_inbound"}
out = json.loads(asyncio.run(agent_tools.execute_tool("create_agent_task", {"agent_contact_id": str(ka.id),
                                                                             "delay_minutes": 30}, ctx, db)))
check("разбор переписки: create_agent_task без просьбы клиента → отказ", not out.get("ok")
      and "клиент об этом не просил" in (out.get("error") or ""), out)
out = json.loads(asyncio.run(agent_tools.execute_tool("trigger_immediate_call", {"agent_contact_id": str(ka.id)},
                                                      ctx, db)))
check("разбор переписки: trigger_immediate_call → отказ", not out.get("ok") and "notify_owner_handoff" in (out.get("error") or ""))
check("чат владельца: политика не мешает", cp.tool_refusal("create_agent_task", {"agent_contact_id": str(ka.id)},
                                                           dict(ctx, surface="chat"), db) is None)
can, why = agent_tools.agent_can_call_contact(db, u, ka)
check("«может ли агент сам позвонить» — нет, причина в разборе", not can and why == cp.REASON_SILENCE_ONLY, why)

# 03.12.2026: клиент сам попросил / назвал время — один звонок можно, с пометкой; «я сам позвоню» — нет
asl = contact("Асель", "+996700222333")
actx = dict(ctx, current_contact_id=str(asl.id))
wa(asl, "inbound", "Давайте я сам позвоню попозже", 3)
out = json.loads(asyncio.run(agent_tools.execute_tool("create_agent_task", {"agent_contact_id": str(asl.id),
                                                                             "delay_minutes": 60}, actx, db)))
check("«я сам позвоню» → звонок не ставим", not out.get("ok"), out)
wa(asl, "inbound", "Хотя нет, позвоните мне через 2 часа", 1)
_args = {"agent_contact_id": str(asl.id), "delay_minutes": 120, "notes": "Обсудить массаж"}
check("клиент назвал время → проверка пропускает, в задаче пометка «клиент сам попросил»",
      cp.tool_refusal("create_agent_task", _args, actx, db) is None and cp.CLIENT_ASKED_MARK in _args["notes"]
      and "через 2 часа" in _args["notes"] and "Обсудить массаж" in _args["notes"], _args)
check("просьба одного клиента не открывает звонок другому",
      cp.tool_refusal("create_agent_task", {"agent_contact_id": str(asl.id)}, dict(ctx), db) is not None)
_vctx = dict(actx, call_direction="outbound", call_status="answered",
             transcript="Агент: Здравствуйте\nКлиент: Я за рулём, перезвоните через час\nАгент: Хорошо")
check("разбор звонка: «перезвоните через час» → звонок можно",
      cp.tool_refusal("trigger_immediate_call", {"agent_contact_id": str(asl.id)}, _vctx, db) is None)
check("разбор звонка: просьбы не было → отказ", cp.tool_refusal(
    "create_agent_task", {"agent_contact_id": str(asl.id)},
    dict(_vctx, transcript="Агент: Здравствуйте\nКлиент: Спасибо, я подумаю"), db) is not None)
check("разбор недозвона: стенограммы нет → отказ", cp.tool_refusal(
    "create_agent_task", {"agent_contact_id": str(asl.id)}, dict(_vctx, call_status="no_answer"), db) is not None)
t_asked = Task(is_agent_task=True, agent_contact_id=asl.id, user_id=u.id, status=TaskStatus.SCHEDULED,
               scheduled_time=datetime.utcnow() + timedelta(hours=2), title="Звонок",
               description=cp.CLIENT_ASKED_MARK + " Клиент: «позвоните через 2 часа»", call_route="wa_first")
check("планировщик: звонок по просьбе клиента — звоним", cp.task_block_reason(t_asked, agent, asl) is None)
check("планировщик: по просьбе клиента второй канал после недозвона — нет", cp.task_block_reason(
    Task(description=cp.CLIENT_ASKED_MARK, call_route="o_fallback", channel="call"), agent, asl) == "calls_off")

from backend.services import silence_call  # noqa: E402
t_model = Task(is_agent_task=True, agent_contact_id=ka.id, user_id=u.id, status=TaskStatus.SCHEDULED,
               scheduled_time=datetime.utcnow() + timedelta(minutes=30), title="Перезвонить", description="")
t_silence = Task(is_agent_task=True, agent_contact_id=ka.id, user_id=u.id, status=TaskStatus.SCHEDULED,
                 scheduled_time=datetime.utcnow(), title="Звонок", description=silence_call.MARK + " клиент молчит",
                 call_route="wa_first")
t_switch = Task(is_agent_task=True, agent_contact_id=ka.id, user_id=u.id, status=TaskStatus.SCHEDULED,
                scheduled_time=datetime.utcnow(), title="Звонок на номер О!", description=silence_call.MARK,
                call_route="o_fallback")
t_owner = Task(is_agent_task=True, agent_contact_id=ka.id, user_id=u.id, status=TaskStatus.SCHEDULED,
               scheduled_time=datetime.utcnow(), title="Позвонить", description="", created_by="owner_chat")
check("планировщик: звонок, поставленный агентом, — отменить", cp.task_block_reason(t_model, agent, ka) == "calls_off")
check("планировщик: звонок «клиент замолчал» — звоним", cp.task_block_reason(t_silence, agent, ka) is None)
check("планировщик: второй канал после недозвона — нет", cp.task_block_reason(t_switch, agent, ka) == "calls_off")
check("планировщик: команда владельца — звоним", cp.task_block_reason(t_owner, agent, ka) is None)
check("прогрев: при «только один звонок» не шлём", not cp.warmup_allowed(t_model, agent, ka))
agent.call_initiative = "agent"
check("прогрев: звонок «клиент замолчал» / повтор системы — не шлём", not cp.warmup_allowed(t_silence, agent, ka)
      and not cp.warmup_allowed(Task(description="Поставлено системой: после недозвона"), agent, ka))
check("прогрев: обычный звонок агента в режиме «по решению агента» — можно", cp.warmup_allowed(t_model, agent, ka))
agent.call_initiative = "silence_only"
db.commit()

from backend.services import call_retry  # noqa: E402
r = asyncio.run(call_retry.ensure_retry_after_no_answer(db, agent, ka, u))
check("недозвон: ни повтора, ни второго канала", r and r.get("reason") == "calls_off"
      and db.query(Task).filter(Task.agent_contact_id == ka.id).count() == 0, r)

# «клиент замолчал» — не чаще раза в неделю
wa(ka, "inbound", "Сколько стоит?", 120)
wa(ka, "outbound", "2 500 сом. На какое время вас записать?", 60)
info = silence_call.due(db, agent, ka, now)
check("клиент молчит 60 мин → один звонок", info is not None)
silence_call.claim(db, ka, info["anchor"], "call", info["prev"])
wa(ka, "inbound", "Подумаю", 50)
wa(ka, "outbound", "Хорошо, напишите, когда решите", 45)
db.refresh(ka)
check("новое молчание через час — второй раз не звоним (неделя)", silence_call.due(db, agent, ka, now) is None)

# ── «Не пишите мне пожалуйста»: ни звонков, ни сообщений по инициативе бота ──
t2 = Task(is_agent_task=True, agent_contact_id=ka.id, user_id=u.id, status=TaskStatus.SCHEDULED,
          scheduled_time=datetime.utcnow() + timedelta(hours=1), title="Перезвонить", description="", channel="call")
db.add(t2)
db.commit()
done = asyncio.run(gi.check(db, agent, u, ka, "whatsapp", "Не пишите мне пожалуйста"))
db.refresh(ka)
db.refresh(t2)
check("«не пишите мне» → разбор идёт (бот коротко ответит)", done is False)
check("«не пишите мне» → запрет звонков и сообщений в карточке", cp.asked_no_messages(ka) and cp.asked_no_calls(ka)
      and ka.marketing_opt_out_at is not None, ka.memory)
check("поставленный агентом звонок отменён", t2.status == TaskStatus.CANCELLED, t2.status)
check("подсказка в разбор: сам не пиши", "просил ему не писать" in cp.situation_hint(ka))
b_ka = book(ka, 1, "12:00")
item = nq.enqueue(db, user_id=u.id, contact_id=ka.id, rule="reminder_2h", text_="Напоминаем…",
                  idem_key=f"t:{b_ka.id}", booking_id=b_ka.id, send_after=datetime.now(timezone.utc) - timedelta(minutes=1))
db.commit()
sent.clear()
asyncio.run(nq.process(db, now=datetime.now(timezone.utc)))
row = db.query(NotificationQueue).filter(NotificationQueue.id == item).first()
check("очередь отправок: клиенту, который просил не писать, — не шлём", row.status == "skipped" and not sent
      and "не писать" in (row.last_error or ""), (row.status, row.last_error))
later = datetime.utcnow() + timedelta(hours=13)
cp.note_client_message(db, ka, "Здравствуйте, можно на завтра записаться?", now=later)
db.commit()
check("клиент сам написал через 13 ч — запрет снят", not cp.asked_no_messages(ka) and not cp.asked_no_calls(ka))

# ── чужой номер: «Оцените визит, Алина» → «я не Алина» ──
al = contact("Алина", "+996555556688")
b_al = book(al, -1, "11:00", source="owner")
b_al.status = "completed"
db.commit()
db.execute(text("INSERT INTO notification_queue (id, user_id, contact_id, booking_id, rule, kind, text, status, "
                "attempts, send_after, idem_key, sent_at, channel) VALUES (gen_random_uuid(), :u, :c, :b, 'review', "
                "'service', 'Спасибо, что пришли к нам, Алина! Оцените…', 'sent', 1, now(), 'rv1', now() - interval '1 hour', "
                "'whatsapp')"), {"u": str(u.id), "c": str(al.id), "b": str(b_al.id)})
db.commit()
sent.clear()
owner_msgs.clear()
done = asyncio.run(gi.check(db, agent, u, al, "whatsapp", "Здравствуйте я не Алина"))
db.refresh(al)
check("«я не Алина» на автоматическое сообщение → извинение, разбор не нужен", done and sent
      and "по ошибке" in sent[0][2], sent)
check("номер помечен чужим, владельцу — исправить номер", cp.wrong_number(al) and owner_msgs
      and "Исправьте номер" in owner_msgs[0] and "Алина" in owner_msgs[0], owner_msgs[:1])
item = nq.enqueue(db, user_id=u.id, contact_id=al.id, rule="birthday", text_="С днём рождения!", idem_key="bd1",
                  kind="marketing", send_after=datetime.now(timezone.utc) - timedelta(minutes=1))
db.commit()
asyncio.run(nq.process(db, now=datetime.now(timezone.utc)))
row = db.query(NotificationQueue).filter(NotificationQueue.id == item).first()
check("чужой номер — автоматические сообщения больше не уходят", row.status == "skipped" and "чужой" in (row.last_error or ""),
      (row.status, row.last_error))
check("подсказка в разбор: номер чужой", "номер в карточке, похоже, чужой" in cp.situation_hint(al))

# старый клиент, который сам писал раньше, — «я не Алина» не считается чужим номером
al2 = contact("Алина", "+996555556699")
wa(al2, "inbound", "Здравствуйте", 600)
db.execute(text("INSERT INTO notification_queue (id, user_id, contact_id, rule, kind, text, status, attempts, "
                "send_after, idem_key, sent_at) VALUES (gen_random_uuid(), :u, :c, 'thanks', 'service', 'Спасибо', 'sent', 1, "
                "now(), 'th2', now() - interval '1 hour')"), {"u": str(u.id), "c": str(al2.id)})
db.commit()
done = asyncio.run(gi.check(db, agent, u, al2, "whatsapp", "я не Алина, я её мама)"))
check("клиент писал нам раньше — не «чужой номер»", done is False and not cp.wrong_number(al2))

# ── имя в сообщении компании на одно время — того, кому уходит ──
from backend.services import automations  # noqa: E402
kr = contact("Карина", "+996772000111")
g1 = book(kr, 2, "15:00", name="Алина")
master2 = bs.create_resource(db, u, name="Мастер 2") if hasattr(bs, "create_resource") else None
if master2 is None:
    from backend.models.booking import BookingResource
    master2 = BookingResource(user_id=u.id, name="Мастер 2", schedule={d: [["09:00", "23:00"]] for d in bs.DAYS})
    db.add(master2)
    db.commit()
st = g1.start_at
g2 = bs.create_booking(db, u, start=st.isoformat(), service_id=svc.id, resource_id=master2.id, client_name="Карина",
                       contact_id=kr.id, source="bot")
db.commit()
check("группа: «Спасибо, …» — по имени того, кто записывал", automations.recipient_name(db, g1) == "Карина",
      automations.recipient_name(db, g1))
check("одна запись: имя из записи", automations.recipient_name(db, b_ka) == "Карина")

# ── номер в записи ≠ номер карточки → автоматика не пишет ──
mm = contact("Айжан", "+996700111222")
b_mm = book(mm, 1, "16:00", phone="+996700111222")
b_mm.client_phone = "+996555999888"
b_mm.source = "owner"
db.commit()
check("номер записи не совпадает с карточкой — «напоминание» не ставим", automations.phone_mismatch(b_mm, mm))
b_mm.source = "bot"
check("записал бот в переписке на другой номер — напоминание уходит тому, кто писал",
      not automations.phone_mismatch(b_mm, mm))
b_mm.source = "owner"
db.commit()
check("совпадает — ставим", not automations.phone_mismatch(b_ka, ka))

# ── журнал: выбрали клиента из подсказки, вписали другой номер → другая карточка ──
old = contact("Алина", "+996700333444")
st2 = datetime.combine((datetime.now(B) + timedelta(days=4)).date(), time(12, 0), B)
nb = bs.create_booking(db, u, start=st2.isoformat(), service_id=svc.id, resource_id=master.id, client_name="Алина",
                       client_phone="+996555123123", contact_id=old.id, source="owner")
db.commit()
check("журнал: другой номер → запись не на старую карточку", str(nb.contact_id) != str(old.id), nb.contact_id)
nb2 = bs.create_booking(db, u, start=(st2 + timedelta(hours=2)).isoformat(), service_id=svc.id, resource_id=master.id,
                        client_name="Алина", client_phone="+996700333444", contact_id=old.id, source="owner")
db.commit()
check("журнал: тот же номер → та же карточка", str(nb2.contact_id) == str(old.id))
bot_b = bs.create_booking(db, u, start=(st2 + timedelta(hours=4)).isoformat(), service_id=svc.id, resource_id=master.id,
                          client_name="Алина", client_phone="+996555123999", contact_id=old.id, source="bot")
db.commit()
check("бот: id карточки главнее номера", str(bot_b.contact_id) == str(old.id))

# ── «Массаж и СПА» по умолчанию: один звонок; после недозвона и записи — тишина ──
agent2 = AgentConfig(user_id=u.id, name="Второй", silence_call_minutes=30, call_window_enabled=False, is_active=True)
db.add(agent2)
db.commit()
check("ниша «Массаж и СПА», настройку не трогали → «только один звонок»", cp.silence_only(agent2) and cp.is_auto_mode(agent2))
agent2.call_initiative = "agent"
db.commit()
check("владелец выбрал «по решению агента» — так и остаётся", not cp.silence_only(agent2))
db.delete(agent2)
db.commit()

nina = contact("Нина", "+996700222333")
base = {"surface": "postcall", "current_contact_id": str(nina.id), "user": u, "user_id": str(u.id),
        "agent_config_id": str(agent.id), "agent_config": agent}
miss = dict(base, call_direction="outbound", call_status="no_answer")
args = {"agent_contact_id": str(nina.id), "message": "Не смогли до вас дозвониться"}
check("недозвон: написать клиенту в WhatsApp — отказ", cp.tool_refusal("whatsapp_send_message", args, miss, db)
      == cp.MISSED_CALL_SEND_REFUSAL)
check("звонок состоялся: написать можно", cp.tool_refusal("whatsapp_send_message", args,
                                                          dict(miss, call_status="answered"), db) is None)
check("переписка: отвечать можно", cp.tool_refusal("whatsapp_send_message", args,
                                                   dict(base, call_direction="whatsapp_inbound"), db) is None)
check("отложенное сообщение «напишу позже» — отказ", cp.tool_refusal("schedule_telegram_message", args,
                                                                     dict(base, call_direction="whatsapp_inbound"), db)
      == cp.LATER_MESSAGE_REFUSAL)
out = json.loads(asyncio.run(agent_tools.execute_tool("whatsapp_send_message", args, miss, db)))
check("execute_tool: после недозвона сообщение не уходит", not out.get("ok") and "не взял трубку" in (out.get("error") or ""), out)

from backend.services import sales_funnel  # noqa: E402
check("салон: бот сам не «дожимает» (оживление, касания, подогрев)", cp.no_followups(agent))
anna = contact("Анна", "+996700444555")
anna.status = "active"
db.commit()
wa(anna, "inbound", "Запишите на массаж спины завтра в 18:00", 26 * 60)
wa(anna, "outbound", "Записала вас, ждём завтра в 18:00 🌿", 25 * 60)
check("без записи: «оживление» сработало бы (для сравнения)", sales_funnel.reengage_action(db, anna) is not None)
book(anna, 1, "18:00")
check("записанной клиентке «оживление» не пишет", sales_funnel.reengage_action(db, anna) is None)
check("записанной клиентке «клиент замолчал» не звоним", silence_call.due(db, agent, anna, now) is None)
sent.clear()
n = asyncio.run(sales_funnel.run_nurture(db))
check("проход воронки у салона — ни одного сообщения", n == 0 and not sent, (n, sent))

# ── API: настройки сохраняются ──
from fastapi.testclient import TestClient  # noqa: E402
from backend.core.security import create_jwt_token  # noqa: E402
cl = TestClient(app_module.app, raise_server_exceptions=False)
H = {"Authorization": f"Bearer {create_jwt_token(u.id)}"}
r = cl.put(f"/api/agent/?agent_id={agent.id}", headers=H,
           json={"call_initiative": "agent", "intimate_guard": False, "forbidden_words": "Девочки, девочки, без белья"})
j = cl.get(f"/api/agent/?agent_id={agent.id}", headers=H).json()
check("API: «по решению агента», защита выключена, свои слова", r.status_code == 200 and j.get("call_initiative") == "agent"
      and j.get("intimate_guard") is False and j.get("forbidden_words") == "девочки, без белья", (r.text[:150], j.get("forbidden_words")))
r = cl.put(f"/api/agent/?agent_id={agent.id}", headers=H, json={"call_initiative": "silence_only"})
j = cl.get(f"/api/agent/?agent_id={agent.id}", headers=H).json()
check("API: «только один звонок»", j.get("call_initiative") == "silence_only")
r = cl.put(f"/api/agent/?agent_id={agent.id}", headers=H, json={"call_initiative": "всегда"})
check("API: неизвестный режим — 400", r.status_code == 400, r.status_code)

print(f"ПРОВАЛОВ: {failures}")
sys.exit(1 if failures else 0)
