"""Instagram: клиент без ответа после сбоя/переподключения, репосты и истории, окно 24 ч, параллельный опрос (03.12.2026).

Владелец: «переподключил Instagram — агент всё равно не отвечает, клиент так и висит». Тред, который поллер
видел впервые, разбирался только за последний час: всё, что клиенты написали за время сбоя подключения,
становилось «базой» и бот это не трогал. Репост публикации без текста приходил пустым и пропускался.
"""
import os
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import asyncio, sys, time, uuid
from datetime import datetime, timedelta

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
from backend.models.agent_connector import AgentConnector
from backend.models.agent_contact import AgentContact
from backend.models.agent_instagram import AgentInstagramConversation, AgentInstagramMessage
from backend.core import instagram_poller as P
from backend.services import instagram_service as ig
from backend.services import composio_service

failures = 0
def check(name, cond, extra=""):
    global failures
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))
    failures += 0 if cond else 1

engine = create_engine("sqlite://")
Base.metadata.create_all(engine, tables=[
    AgentConnector.__table__, AgentContact.__table__, AgentInstagramConversation.__table__,
    AgentInstagramMessage.__table__,
])
db = sessionmaker(bind=engine)()
AGENT, USER = uuid.uuid4(), uuid.uuid4()
OWN = "990000000000042"
conn = AgentConnector(id=uuid.uuid4(), agent_config_id=AGENT, user_id=USER, toolkit="instagram",
                      status="connected", composio_user_id="agent_x", external_account_id=OWN,
                      connected_email="@salon", reply_delay_seconds=5)
db.add(conn); db.commit()

now = datetime.utcnow()
def iso(dt): return dt.strftime("%Y-%m-%dT%H:%M:%S+0000")
def msg(mid, minutes_ago, frm, text, **extra):
    to = "880" if frm == OWN else OWN
    d = {"id": mid, "created_time": iso(now - timedelta(minutes=minutes_ago)),
         "from": {"id": frm, "username": "salon" if frm == OWN else f"u{frm}"},
         "to": {"data": [{"id": to}]}, "message": text}
    d.update(extra)
    return d

dispatched = []
async def fake_inbound(agent_id, contact_id, text):
    dispatched.append(text)

async def process(conv_id, raw, row=None):
    dispatched.clear()
    parsed = P._parse_messages(raw)
    ran = await P._process_conversation(db, conn, row, conv_id, parsed, {OWN}, "salon", fake_inbound)
    await asyncio.sleep(0)
    return ran

async def run():
    # 1. Клиент написал 3 часа назад (подключение тогда не работало), никто не ответил → бот отвечает
    ran = await process("c1", [msg("a2", 175, "111", "Есть время на завтра?"), msg("a1", 180, "111", "Здравствуйте")])
    check("клиент без ответа 3 ч назад — разбор запущен", ran and dispatched and "Есть время" in dispatched[-1]
          and "Здравствуйте" in dispatched[-1], dispatched)

    # 2. Клиент писал 3 ч назад, вы ответили 2 ч назад — старое не разбираем
    ran = await process("c2", [msg("b2", 120, OWN, "Да, есть"), msg("b1", 180, "222", "Есть время?")])
    check("клиенту уже ответили — разбора нет", not ran and not dispatched, dispatched)
    row2 = db.query(AgentInstagramConversation).filter_by(ig_conversation_id="c2").first()
    check("тред отмечен просмотренным", row2 is not None and row2.last_processed_at is not None)

    # 3. Клиент писал 30 ч назад — окно Instagram закрыто, не трогаем
    ran = await process("c3", [msg("c1", 30 * 60, "333", "Алло")])
    check("сообщение старше суток в новом треде — без разбора", not ran and not dispatched)

    # 4. Старый тред с watermark двухдневной давности, клиент написал 26 ч назад — сохранить, не разбирать
    row4 = AgentInstagramConversation(agent_config_id=AGENT, ig_conversation_id="c4", igsid="444",
                                      ig_username="u444", last_processed_at=now - timedelta(days=2))
    db.add(row4); db.commit()
    ran = await process("c4", [msg("d1", 26 * 60, "444", "Сколько стоит?")], row=row4)
    stored = db.query(AgentInstagramMessage).filter_by(ig_message_id="d1").first()
    check("окно 24 ч закрыто — сообщение сохранено", stored is not None and stored.direction == "inbound")
    check("окно 24 ч закрыто — бот не запускается", not ran and not dispatched)

    # 5. Репост публикации без текста — бот его видит
    ran = await process("c5", [msg("e1", 2, "555", "", shares={"data": [{"link": "https://www.instagram.com/p/ABC/"}]})])
    check("репост публикации дошёл до бота", ran and dispatched and "переслал публикацию" in dispatched[-1]
          and "instagram.com/p/ABC" in dispatched[-1], dispatched)

    # 6. Текст + ответ на историю — оба в сообщении
    ran = await process("c6", [msg("f1", 2, "666", "А это сколько?", story={"reply_to": {"id": "s1", "link": "x"}})])
    check("ответ на историю + текст", ran and "А это сколько?" in dispatched[-1] and "историю" in dispatched[-1], dispatched)

    # 7. Только неподдерживаемое вложение — бот просит написать словами
    ran = await process("c7", [msg("g1", 2, "777", "", is_unsupported=True)])
    check("неподдерживаемое вложение — подсказка боту", ran and dispatched and dispatched[-1] == ig.UNSUPPORTED_NOTE, dispatched)

    # 8. Свой репост — не превращается в «клиент переслал»
    parsed = P._parse_messages([msg("h1", 2, OWN, "", shares={"data": [{"link": "https://www.instagram.com/p/Z/"}]})])
    for m in parsed:
        m["own"] = P._is_own(m, {OWN}, "salon")
        if not m["own"]:
            P._client_text(m)
    check("свой репост не помечается как сообщение клиента", parsed[0]["text"] == "", parsed[0]["text"])

    # 9. Порог первого просмотра
    def pm(minutes, own, text="x"):
        return {"ts": now - timedelta(minutes=minutes), "own": own, "text": text, "attachments": []}
    t = P._first_look_threshold([pm(300, False), pm(200, False)], now)
    check("хвост клиента: порог = его первое сообщение", abs((t - (now - timedelta(minutes=300))).total_seconds()) < 1)
    t = P._first_look_threshold([pm(30 * 60, False), pm(20, False)], now)
    check("хвост клиента длиннее 23 ч — обрезан до 23 ч",
          abs((t - (now - timedelta(hours=P.UNANSWERED_LOOKBACK_HOURS))).total_seconds()) < 1)
    t = P._first_look_threshold([pm(300, False), pm(10, True)], now)
    check("последним написали мы — прежний час", abs((t - (now - timedelta(minutes=60))).total_seconds()) < 1)

    # 10. Поля сообщений: Composio не принял shares/story — откат на прежние поля и запоминание
    calls = []
    async def fake_exec(slug, args, uid):
        calls.append(args.get("fields"))
        if args.get("fields") and "shares" in args["fields"]:
            return {"ok": False, "error": "(#100) Tried accessing nonexisting field (shares)"}
        return {"ok": True, "data": {"data": {"data": [{"id": "z", "created_time": iso(now), "message": "hi"}]}}}
    real_exec = composio_service.execute
    composio_service.execute = fake_exec
    ig._FIELDS_LEVEL = 0
    r1 = await ig.list_messages("u", "c", 5)
    r2 = await ig.list_messages("u", "c", 5)
    composio_service.execute = real_exec
    ig._FIELDS_LEVEL = 0
    check("отказ полей — сообщения всё равно получены", r1["ok"] and r1["messages"] and r2["ok"])
    check("отказ запомнен: второй тред — сразу прежние поля", len(calls) == 3 and "shares" not in (calls[2] or ""), calls)

    # 11. Треды снимаются параллельно, порядок сохраняется
    async def fake_me(_u):
        return {"ok": True, "ids": [OWN], "id": OWN, "username": "salon"}
    async def fake_convs(_u, limit=15):
        return {"ok": True, "conversations": [{"id": f"p{i}", "updated_time": iso(now)} for i in range(8)]}
    async def fake_msgs(_u, cid, limit=15):
        await asyncio.sleep(0.3)
        return {"ok": True, "messages": [msg(f"{cid}-1", 1, OWN, "ответ")]}
    saved = (ig.get_me, ig.list_conversations, ig.list_messages)
    ig.get_me, ig.list_conversations, ig.list_messages = fake_me, fake_convs, fake_msgs
    P._OWN_CACHE.clear()
    t0 = time.monotonic()
    await P._poll_connector(db, conn)
    took = time.monotonic() - t0
    ig.get_me, ig.list_conversations, ig.list_messages = saved
    check("8 тредов по 0,3 с — параллельно (< 1,2 с)", took < 1.2, f"{took:.2f} с")
    seen = {r.ig_conversation_id for r in db.query(AgentInstagramConversation).all()}
    check("все 8 тредов разобраны", all(f"p{i}" in seen for i in range(8)), sorted(seen))

    # 12. Поиск диалога клиента: страницы списка, отказ fields=participants → по отправителям сообщений
    calls12 = []
    pages = {
        None: {"data": {"data": [{"id": "t1", "updated_time": iso(now)}, {"id": "t2", "updated_time": iso(now - timedelta(hours=1))}],
                        "paging": {"cursors": {"after": "CUR2"}, "next": "https://graph/next"}}},
        "CUR2": {"data": {"data": [{"id": "t3", "updated_time": iso(now - timedelta(days=3))}],
                          "paging": {"cursors": {"after": "END"}}}},
    }
    peers12 = {"t1": "111", "t2": "222", "t3": "333"}
    async def fake_exec12(slug, args, uid):
        calls12.append((slug, dict(args)))
        if slug == "INSTAGRAM_LIST_ALL_CONVERSATIONS":
            if args.get("fields"):
                return {"ok": False, "error": "(#100) fields not allowed"}
            return {"ok": True, "data": pages[args.get("after")]}
        cid = args["conversation_id"]
        return {"ok": True, "data": {"data": {"data": [
            msg(f"{cid}-2", 1, OWN, "ответ", to={"data": [{"id": peers12[cid], "username": f"u{peers12[cid]}"}]}),
            msg(f"{cid}-1", 2, peers12[cid], "вопрос")]}}}
    composio_service.execute = fake_exec12
    ig._CONV_FIELDS_OK, ig._FIELDS_LEVEL = True, 0
    hit = await ig.find_thread("u", "@U333", {OWN}, "salon", max_threads=100, page_size=2)
    check("клиент на второй странице найден по отправителю", (hit["found"] or {}).get("id") == "t3", hit)
    check("просмотрено 3 диалога, курсор второй страницы передан",
          hit["scanned"] == 3 and any(a.get("after") == "CUR2" for s_, a in calls12), hit)
    check("отказ participants запомнен", ig._CONV_FIELDS_OK is False)
    miss = await ig.find_thread("u", "nobody", {OWN}, "salon", max_threads=100, page_size=2)
    check("чужого клиента нет — found=None, видны даты", miss["found"] is None and miss["scanned"] == 3
          and miss["newest"] and miss["oldest"] and miss["newest"] > miss["oldest"], miss)

    # participants отданы — сообщения не запрашиваются
    calls12.clear()
    async def fake_exec_part(slug, args, uid):
        calls12.append(slug)
        return {"ok": True, "data": {"data": [
            {"id": "q1", "updated_time": iso(now), "participants": {"data": [{"username": "salon"}, {"username": "Aigerim_K"}]}}]}}
    composio_service.execute = fake_exec_part
    ig._CONV_FIELDS_OK = True
    hit = await ig.find_thread("u", "aigerim_k", {OWN}, "salon")
    check("найден по participants без запроса сообщений", (hit["found"] or {}).get("id") == "q1"
          and "INSTAGRAM_LIST_ALL_MESSAGES" not in calls12, calls12)

    # список не получен вовсе
    async def fake_exec_err(slug, args, uid):
        return {"ok": False, "error": "connection expired"}
    composio_service.execute = fake_exec_err
    hit = await ig.find_thread("u", "x", {OWN}, "salon")
    check("ошибка списка — ok=False с текстом", hit["ok"] is False and "expired" in str(hit["error"]), hit)
    composio_service.execute = real_exec
    ig._CONV_FIELDS_OK, ig._FIELDS_LEVEL = True, 0

asyncio.run(run())
print("\nOK" if not failures else f"\nFAILURES: {failures}")
sys.exit(1 if failures else 0)
