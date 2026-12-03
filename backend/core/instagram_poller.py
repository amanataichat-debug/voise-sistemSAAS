"""
Instagram Poller — периодический опрос входящих DM подключённых
Instagram-коннекторов агентов (Composio, toolkit INSTAGRAM).

У тулкита INSTAGRAM нет триггеров/вебхуков через Composio, поэтому — поллинг
(как telegram_user_poller у личного Telegram): раз в check_interval секунд для
каждого коннектора со status='connected' снимается срез DM-тредов
(LIST_ALL_CONVERSATIONS → LIST_ALL_MESSAGES), новые входящие сохраняются в
agent_instagram_messages и уходят в PostCall-оркестратор
(handle_inbound_instagram), который отвечает клиенту тулзой
instagram_send_message.

Мультиворкер: startup запускает поллер в КАЖДОМ воркере, коннектор достаётся
ровно одному через атомарный claim по БД (agent_connectors.last_poll_at) — та
же схема, что у telegram_user_poller.

Идемпотентность: входящие сохраняются в тред и watermark
(conversation.last_processed_at) продвигается ДО запуска оркестратора; дедуп —
по ig_message_id (mid Graph API).

Переписка v2: свои сообщения, которых нет среди отправок агента (по
ig_message_id), написал владелец из приложения Instagram — они сохраняются в
тред (sent_by='owner') и ставят паузу агента с клиентом (agent_pause). Пока
последнее сообщение клиента моложе connector.reply_delay_seconds, тред
откладывается; воркер помнит срок (_DUE) и опрашивает коннектор снова ровно к
нему, а не через целый интервал (15.11.2026: раньше задержка = настройка + до 90 с).
На время опроса claim ставит last_poll_at в будущее (аренда), так что ранний
повторный опрос не пересекается с опросом другого воркера.

Первый опрос нового треда: чтобы при подключении агент не бросился отвечать
на всю старую переписку, для тредов без watermark обрабатываются только
сообщения свежее NEW_CONVERSATION_LOOKBACK_MINUTES; остальное молча
становится baseline'ом.
"""

import asyncio
import time
from datetime import datetime, timedelta

from sqlalchemy import or_

from backend.core.logging import get_logger
from backend.core.spawn import spawn
from backend.db.session import SessionLocal
from backend.services import agent_pause
from backend.services import instagram_service as ig

logger = get_logger(__name__)

# Интервал опроса и «протухание» claim'а (чуть меньше интервала; IG_POLL_SECONDS, по умолчанию 45 с).
from backend.core.config import settings as _settings  # noqa: E402
CHECK_INTERVAL_SECONDS = max(15, int(getattr(_settings, "IG_POLL_SECONDS", 20) or 20))
CLAIM_CUTOFF_SECONDS = CHECK_INTERVAL_SECONDS - 5
# Пока опрос идёт, last_poll_at стоит в будущем на столько (аренда опроса).
POLL_LEASE_SECONDS = 120
# Ранний опрос к сроку «Отвечать через N секунд» — не чаще, чем раз в столько.
EARLY_MIN_GAP_SECONDS = 2
# Минимальный шаг цикла поллера.
LOOP_STEP_SECONDS = 1.0

# connector_id(str) → datetime (UTC), когда отложенный тред пора разобрать.
_DUE: dict = {}
# connector_id(str) → {at, ok, error, conversations, fetched} — последний опрос (для кабинета).
POLL_STATUS: dict = {}

# Сколько тредов смотрим за тик и сколько сообщений берём из треда.
POLL_CONVERSATIONS_LIMIT = 15
POLL_MESSAGES_PER_CONVERSATION = 15

# Своё сообщение, которого нет среди отправок агента, моложе этого — ещё может
# оказаться отправкой агента, не успевшей записаться в БД; ждём тик.
OWNER_ECHO_GRACE_SECONDS = 20

# Максимум запусков оркестратора с одного коннектора за тик.
MAX_CONVERSATION_RUNS_PER_TICK = 5
# Максимум тредов, у которых за тик снимаем сообщения.
MAX_CONVERSATION_FETCH_PER_TICK = 10

# Тред без watermark (первый раз видим): обрабатываем только сообщения свежее
# этого окна, остальные — baseline. Поллер ходит каждые ~45 с, так что живые
# новые сообщения в окно попадают всегда.
NEW_CONVERSATION_LOOKBACK_MINUTES = 60   # было 15: опрос, вставший на 15+ мин, навсегда пропускал новых клиентов
# …но если последним в треде написал КЛИЕНТ и ему никто не ответил — берём весь его «хвост» за сутки
# (окно ответа Instagram — 24 ч, час запаса на опрос и разбор). 03.12.2026: подключение устарело,
# владелец переподключил Instagram — все, кто написал за время сбоя (дольше часа назад), так и
# остались без ответа: их треды становились «базой» и бот их не трогал.
UNANSWERED_LOOKBACK_HOURS = 23
# Окно ответа Instagram: на сообщение старше бот ответить уже не сможет (ошибка 2534022) —
# сообщение сохраняем в тред, разбор не запускаем (кредиты не тратим).
REPLY_WINDOW_HOURS = 24
# Сколько тредов снимаем параллельно (каждый запрос к Composio — 1–2 с; по очереди 10 тредов = 15+ с).
FETCH_CONCURRENCY = 4

# Автоответ Instagram («Мгновенный ответ», ответы на частые вопросы рекламы) приходит от своего аккаунта —
# раньше считался «владелец ответил сам» и ставил бота на паузу: клиент из рекламы получал автоответ и
# больше ничего (01.12.2026). Автоответ = ушёл в первые AUTO_REPLY_SECONDS после сообщения клиента
# или тот же текст уже уходил в другие диалоги (шаблон).
AUTO_REPLY_SECONDS = 12
AUTO_TEMPLATE_MIN_LEN = 20


async def start_instagram_poller(check_interval: int = CHECK_INTERVAL_SECONDS):
    """Запуск поллера. No-op, если Composio/Instagram не настроены на сервере."""
    if not ig.is_configured():
        logger.info("[IG-POLLER] Instagram connector not configured, poller disabled")
        return

    logger.info(f"[IG-POLLER] Started (check every {check_interval}s, early re-poll at reply delay)")
    loop = asyncio.get_running_loop()
    last_full = 0.0
    while True:
        try:
            now_utc = datetime.utcnow()
            due_ids = [cid for cid, due in list(_DUE.items()) if due <= now_utc]
            if loop.time() - last_full >= check_interval:
                last_full = loop.time()
                await _tick()
            elif due_ids:
                await _tick(only=due_ids, min_gap=EARLY_MIN_GAP_SECONDS)
        except Exception as e:
            logger.error(f"[IG-POLLER] tick error: {e}", exc_info=True)
        await asyncio.sleep(LOOP_STEP_SECONDS)


async def _tick(only=None, min_gap=None):
    from backend.models.agent_connector import AgentConnector

    db = SessionLocal()
    try:
        connector_ids = [
            row.id for row in db.query(AgentConnector.id).filter(
                AgentConnector.toolkit == "instagram",
                AgentConnector.status == "connected",
            ).all()
        ]
        if only is not None:
            only = {str(x) for x in only}
            connector_ids = [c for c in connector_ids if str(c) in only]
            for cid in only - {str(c) for c in connector_ids}:
                _DUE.pop(cid, None)
        for connector_id in connector_ids:
            token = _claim(db, connector_id, min_gap)
            if token is None:
                continue
            _DUE.pop(str(connector_id), None)
            connector = db.query(AgentConnector).filter(
                AgentConnector.id == connector_id
            ).first()
            if not connector:
                continue
            try:
                await _poll_connector(db, connector)
            except Exception as e:
                logger.error(f"[IG-POLLER] connector {connector_id} poll error: {e}", exc_info=True)
                _note_status(connector_id, ok=False, error=f"{type(e).__name__}: {e}")
                try:
                    db.rollback()
                except Exception:
                    pass
            finally:
                _release(db, connector_id, token)
    finally:
        db.close()


def _claim(db, connector_id, min_gap=None):
    """
    Атомарно занять коннектор (ровно один воркер из всех). На время опроса
    last_poll_at = now + POLL_LEASE_SECONDS, после — время конца опроса
    (_release). min_gap — ранний опрос к сроку отложенного треда.
    Возвращает токен аренды или None.
    """
    from backend.models.agent_connector import AgentConnector

    now = datetime.utcnow()
    gap = CLAIM_CUTOFF_SECONDS if min_gap is None else min_gap
    cutoff = now - timedelta(seconds=gap)
    token = now + timedelta(seconds=POLL_LEASE_SECONDS)
    claimed = db.query(AgentConnector).filter(
        AgentConnector.id == connector_id,
        or_(
            AgentConnector.last_poll_at.is_(None),
            AgentConnector.last_poll_at < cutoff,
        ),
    ).update({"last_poll_at": token}, synchronize_session=False)
    db.commit()
    return token if claimed else None


def _release(db, connector_id, token) -> None:
    from backend.models.agent_connector import AgentConnector
    try:
        db.rollback()
        db.query(AgentConnector).filter(
            AgentConnector.id == connector_id,
            AgentConnector.last_poll_at == token,
        ).update({"last_poll_at": datetime.utcnow()}, synchronize_session=False)
        db.commit()
    except Exception as e:
        logger.warning(f"[IG-POLLER] release failed for {connector_id}: {e}")
        try:
            db.rollback()
        except Exception:
            pass


def _note_status(connector_id, **fields) -> None:
    st = POLL_STATUS.setdefault(str(connector_id), {})
    st.update(fields)
    st["at"] = datetime.utcnow()


def _set_error(db, connector, error) -> None:
    """Причина сбоя опроса — в строку коннектора (кабинет читает её с любого воркера)."""
    value = (str(error)[:500] if error else None)
    if getattr(connector, "last_error", None) == value:
        return
    try:
        connector.last_error = value
        db.commit()
    except Exception:
        db.rollback()


def schedule_due(connector_id, due: datetime) -> None:
    key = str(connector_id)
    cur = _DUE.get(key)
    if cur is None or due < cur:
        _DUE[key] = due


# Свой аккаунт: id из INSTAGRAM_GET_USER_INFO живут в external_account_id
# (через запятую), username — в памяти процесса (обновление раз в час).
_OWN_CACHE: dict = {}
OWN_REFRESH_SECONDS = 3600


def _stored_own_ids(connector) -> set:
    return {x.strip() for x in (connector.external_account_id or "").split(",") if x.strip()}


def _persist_own_ids(connector, ids) -> None:
    current = _stored_own_ids(connector)
    if not ids or set(ids) <= current:
        return
    ordered = [x for x in (connector.external_account_id or "").split(",") if x.strip()]
    ordered += [x for x in ids if x not in current]
    out = ""
    for x in ordered:
        cand = f"{out},{x}" if out else x
        if len(cand) <= 64:
            out = cand
    connector.external_account_id = out
    logger.info(f"[IG-POLLER] own IG ids for connector {connector.id}: {out}")


async def _own_identity(db, connector):
    """
    (множество своих id, свой username в нижнем регистре).

    05.11.2026: свой id брался один (`id` из INSTAGRAM_GET_USER_INFO), а в DM
    `from.id` своего аккаунта — другой (`user_id`). Ответы владельца клиентам
    считались входящими «от клиента», все треды склеились в карточку с именем
    своего аккаунта, агент отвечал сам себе и позвонил на номер, который
    владелец отправил клиенту. Теперь «свой» = любой из id аккаунта ИЛИ свой
    username, плюс id, выученные по переписке (_learn_own_ids).
    """
    ids = _stored_own_ids(connector)
    username = ""
    if (connector.connected_email or "").startswith("@"):
        username = connector.connected_email[1:]
    key = str(connector.id)
    cached = _OWN_CACHE.get(key)
    if cached and time.time() - cached[0] < OWN_REFRESH_SECONDS:
        ids |= cached[1]
        username = cached[2] or username
    else:
        composio_user_id = connector.composio_user_id or f"agent_{connector.agent_config_id}"
        me = await ig.get_me(composio_user_id)
        me_ids = set(me.get("ids") or ([me["id"]] if me.get("id") else []))
        me_user = (me.get("username") or "").lstrip("@")
        _OWN_CACHE[key] = (time.time(), me_ids, me_user)
        if me.get("ok"):
            ids |= me_ids
            username = me_user or username
            if me_user and not connector.connected_email:
                connector.connected_email = f"@{me_user}"
            _persist_own_ids(connector, me_ids)
            db.commit()
        else:
            logger.warning(f"[IG-POLLER] failed to resolve own IG account for connector {connector.id}: {me.get('error')}")
    return ids, username.lower()


def _parse_messages(messages) -> list:
    """Graph-сообщения → [{mid, ts, from_id, from_username, to:[(id, username)], text, attachments}], старые → новые."""
    parsed = []
    for m in messages or []:
        if not isinstance(m, dict):
            continue
        frm = m.get("from") or {}
        to_raw = m.get("to") or {}
        to_list = to_raw.get("data") if isinstance(to_raw, dict) else to_raw
        to = []
        for t in to_list or []:
            if isinstance(t, dict) and t.get("id"):
                to.append((str(t.get("id")), t.get("username")))
        parsed.append({
            "mid": str(m.get("id") or ""),
            "ts": ig.parse_ig_time(m.get("created_time")),
            "from_id": str(frm.get("id") or ""),
            "from_username": frm.get("username"),
            "to": to,
            "text": (m.get("message") or "").strip(),
            "attachments": ig.parse_attachments(m),
            # репост публикации / ответ на историю — дописывается к сообщению КЛИЕНТА (_client_text)
            "extra": ig.message_extras_text(m),
            "unsupported": bool(m.get("is_unsupported")),
        })
    parsed = [m for m in parsed if m["mid"] and m["ts"]]
    parsed.sort(key=lambda m: m["ts"])
    return parsed


def _auto_own(db, agent_config_id, conv_id, m, parsed) -> bool:
    """Своё сообщение — автоответ Instagram, а не владелец (см. AUTO_REPLY_SECONDS)."""
    prev_in = [x["ts"] for x in parsed if not x["own"] and x["ts"] <= m["ts"] + timedelta(seconds=2)]
    if prev_in and (m["ts"] - max(prev_in)).total_seconds() <= AUTO_REPLY_SECONDS:
        return True
    text = (m.get("text") or "").strip()
    if len(text) < AUTO_TEMPLATE_MIN_LEN:
        return False
    try:
        from backend.models.agent_instagram import AgentInstagramMessage as M
        others = (db.query(M.ig_conversation_id).filter(
            M.agent_config_id == agent_config_id, M.direction == "outbound", M.sent_by.in_(("owner", "auto")),
            M.body == text, M.ig_conversation_id != conv_id,
            M.created_at >= datetime.utcnow() - timedelta(days=30)).distinct().limit(2).all())
        return len(others) >= 2
    except Exception as e:
        db.rollback()
        logger.warning(f"[IG-POLLER] auto-reply check: {e}")
        return False


def _is_own(m, own_ids, own_username) -> bool:
    if m["from_id"] and m["from_id"] in own_ids:
        return True
    return bool(own_username and (m.get("from_username") or "").lstrip("@").lower() == own_username)


def _learn_own_ids(db, connector, own_ids, own_username, fetched, rows) -> set:
    """
    Доучить свои id по переписке:
      • from.username == свой username → from.id свой;
      • mid совпал с нашей отправкой (агент или владелец из инбокса) → from.id свой;
      • id участвует в ≥2 разных тредах (свой аккаунт есть в каждом, клиент — в своём);
      • один igsid у ≥2 сохранённых тредов — это свой аккаунт (след старой ошибки).
    """
    from backend.models.agent_instagram import AgentInstagramMessage

    learned = set()
    all_mids = []
    by_mid = {}
    conv_participants = {}
    for conv_id, _row, parsed in fetched:
        parts = set()
        for m in parsed:
            all_mids.append(m["mid"])
            by_mid[m["mid"]] = m
            if m["from_id"]:
                parts.add(m["from_id"])
            for tid, _tu in m["to"]:
                parts.add(tid)
            if own_username and (m.get("from_username") or "").lstrip("@").lower() == own_username and m["from_id"]:
                learned.add(m["from_id"])
            for tid, tu in m["to"]:
                if own_username and (tu or "").lstrip("@").lower() == own_username:
                    learned.add(tid)
        conv_participants[conv_id] = parts

    if all_mids:
        agent_sent = db.query(AgentInstagramMessage.ig_message_id).filter(
            AgentInstagramMessage.agent_config_id == connector.agent_config_id,
            AgentInstagramMessage.ig_message_id.in_(all_mids),
            AgentInstagramMessage.direction == "outbound",
        ).all()
        for (mid,) in agent_sent:
            m = by_mid.get(mid)
            if m and m["from_id"]:
                learned.add(m["from_id"])

    counts = {}
    for parts in conv_participants.values():
        for pid in parts:
            counts[pid] = counts.get(pid, 0) + 1
    learned |= {pid for pid, c in counts.items() if c >= 2}

    igsid_counts = {}
    for r in rows:
        if r.igsid:
            igsid_counts[r.igsid] = igsid_counts.get(r.igsid, 0) + 1
    learned |= {i for i, c in igsid_counts.items() if c >= 2}

    new = learned - own_ids
    if new:
        logger.warning(f"[IG-POLLER] connector {connector.id}: learned own IG ids {sorted(new)}")
        _persist_own_ids(connector, new)
        db.commit()
    return own_ids | learned


def _row_broken(row, own_ids, own_username) -> bool:
    """Тред привязан к СВОЕМУ аккаунту вместо клиента (след ошибки до 06.11.2026)."""
    if row is None:
        return False
    if row.igsid and row.igsid in own_ids:
        return True
    return bool(own_username and (row.ig_username or "").lstrip("@").lower() == own_username)


async def _poll_connector(db, connector):
    from backend.models.agent_instagram import AgentInstagramConversation
    from backend.services.agent_orchestrator import handle_inbound_instagram

    own_ids, own_username = await _own_identity(db, connector)
    if not own_ids and not own_username:
        _note_status(connector.id, ok=False, error="own_account_unknown")
        _set_error(db, connector, "own_account_unknown")
        logger.warning(f"[IG-POLLER] connector {connector.id}: не удалось узнать свой аккаунт Instagram — "
                       f"сообщения не разбираются (проверьте подключение Instagram)")
        return  # не знаем свой аккаунт — направление не отличить, пропускаем тик

    composio_user_id = connector.composio_user_id or f"agent_{connector.agent_config_id}"
    convs = await ig.list_conversations(composio_user_id, limit=POLL_CONVERSATIONS_LIMIT)
    if not convs.get("ok"):
        logger.warning(f"[IG-POLLER] list_conversations failed for connector {connector.id}: {convs.get('error')}")
        _note_status(connector.id, ok=False, error=f"list_conversations: {convs.get('error')}")
        _set_error(db, connector, f"list_conversations: {convs.get('error')}")
        return
    _set_error(db, connector, None)
    _note_status(connector.id, ok=True, error=None, conversations=len(convs.get("conversations") or []),
                 own_username=own_username or None)

    rows = db.query(AgentInstagramConversation).filter(
        AgentInstagramConversation.agent_config_id == connector.agent_config_id
    ).all()
    by_conv_id = {r.ig_conversation_id: r for r in rows}

    # Сначала снимаем сообщения изменившихся тредов, потом по ним доучиваем
    # свои id и только после этого разбираем направление.
    candidates = []
    for conv in convs.get("conversations", []):
        conv_id = str(conv.get("id") or "")
        if not conv_id:
            continue
        row = by_conv_id.get(conv_id)
        updated_at = ig.parse_ig_time(conv.get("updated_time"))

        # Тред не менялся с последней обработки — сообщений не дёргаем
        # (кроме сломанных: их надо перепривязать к настоящему клиенту).
        if row is not None and row.last_processed_at and updated_at \
                and updated_at <= row.last_processed_at \
                and not _row_broken(row, own_ids, own_username):
            continue
        if len(candidates) >= MAX_CONVERSATION_FETCH_PER_TICK:
            break
        candidates.append((conv_id, row))

    # Сообщения тредов — параллельно (FETCH_CONCURRENCY), порядок тредов сохраняется.
    sem = asyncio.Semaphore(FETCH_CONCURRENCY)

    async def _fetch(conv_id):
        async with sem:
            return await ig.list_messages(composio_user_id, conv_id, limit=POLL_MESSAGES_PER_CONVERSATION)

    results = await asyncio.gather(*[_fetch(cid) for cid, _r in candidates], return_exceptions=True)
    fetched = []
    for (conv_id, row), msgs in zip(candidates, results):
        if isinstance(msgs, Exception) or not msgs.get("ok"):
            err = msgs if isinstance(msgs, Exception) else msgs.get("error")
            logger.warning(f"[IG-POLLER] list_messages failed conv={conv_id}: {err}")
            continue
        parsed = _parse_messages(msgs.get("messages", []))
        if parsed:
            fetched.append((conv_id, row, parsed))

    if not fetched:
        db.commit()
        return
    own_ids = _learn_own_ids(db, connector, own_ids, own_username, fetched, rows)

    runs = 0
    for conv_id, row, parsed in fetched:
        if runs >= MAX_CONVERSATION_RUNS_PER_TICK:
            break  # watermark не двигали — тред разберём в следующий тик
        processed = await _process_conversation(
            db, connector, row, conv_id, parsed, own_ids, own_username,
            handle_inbound_instagram,
        )
        if processed:
            runs += 1

    db.commit()


async def _process_conversation(db, connector, row, conv_id, parsed, own_ids, own_username,
                                handle_inbound_instagram) -> bool:
    """
    Обработать один тред: сохранить новые сообщения, привязать/создать контакт,
    продвинуть watermark и (для входящих) запустить оркестратор.
    parsed — результат _parse_messages (старые → новые).
    Возвращает True, если оркестратор был запущен.
    """
    from backend.models.agent_contact import AgentContact
    from backend.models.agent_instagram import AgentInstagramConversation, AgentInstagramMessage

    if not parsed:
        return False
    for m in parsed:
        m["own"] = _is_own(m, own_ids, own_username)
        if not m["own"]:
            _client_text(m)

    newest_ts = parsed[-1]["ts"]

    # Собеседник (клиент) — автор любого НЕ своего сообщения; если в треде пока
    # пишет только владелец — получатель его сообщения.
    peer = None
    other = next((m for m in reversed(parsed) if not m["own"] and m["from_id"]), None)
    if other is not None:
        peer = (other["from_id"], other["from_username"])
    else:
        for m in reversed(parsed):
            for tid, tu in m["to"]:
                if tid not in own_ids and (tu or "").lstrip("@").lower() != own_username:
                    peer = (tid, tu)
                    break
            if peer:
                break

    # Ремонт треда, привязанного к своему же аккаунту (ошибка до 06.11.2026):
    # igsid → настоящий клиент, карточку «своего аккаунта» отвязываем, ниже
    # сообщения треда переедут в карточку клиента.
    if _row_broken(row, own_ids, own_username):
        logger.warning(
            f"[IG-POLLER] conv {conv_id}: тред был привязан к своему аккаунту "
            f"({row.igsid} @{row.ig_username}) — перепривязываю к клиенту {peer}"
        )
        row.igsid = peer[0] if peer else None
        row.ig_username = peer[1] if peer else None
        move_from_contact_id = row.agent_contact_id
        row.agent_contact_id = None
        target = _contact_for_row(db, connector, row, create=True)
        if move_from_contact_id and target is not None and target.id != move_from_contact_id:
            moved = db.query(AgentInstagramMessage).filter(
                AgentInstagramMessage.agent_config_id == connector.agent_config_id,
                AgentInstagramMessage.ig_conversation_id == conv_id,
                AgentInstagramMessage.agent_contact_id == move_from_contact_id,
            ).update({"agent_contact_id": target.id}, synchronize_session=False)
            logger.warning(f"[IG-POLLER] conv {conv_id}: {moved} сообщений перенесены в карточку клиента {target.id}")
        db.commit()

    if row is None:
        row = AgentInstagramConversation(
            agent_config_id=connector.agent_config_id,
            ig_conversation_id=conv_id,
            igsid=(peer[0] if peer else None),
            ig_username=(peer[1] if peer else None),
        )
        db.add(row)
        db.flush()
    elif peer:
        if peer[0] and not row.igsid:
            row.igsid = peer[0]
        if peer[1]:
            row.ig_username = peer[1]

    # Свои сообщения, ошибочно сохранённые как входящие «от клиента», — это
    # писал владелец: исправляем направление.
    own_mids = [m["mid"] for m in parsed if m["own"]]
    if own_mids:
        fixed = db.query(AgentInstagramMessage).filter(
            AgentInstagramMessage.agent_config_id == connector.agent_config_id,
            AgentInstagramMessage.ig_message_id.in_(own_mids),
            AgentInstagramMessage.direction == "inbound",
        ).update({"direction": "outbound", "sent_by": "owner"}, synchronize_session=False)
        if fixed:
            logger.warning(f"[IG-POLLER] conv {conv_id}: {fixed} сообщений владельца были записаны как входящие — исправлено")

    # Порог «новизны»: watermark; для незнакомого треда — короткое окно,
    # чтобы не отвечать на старую переписку после подключения.
    threshold = row.last_processed_at
    if threshold is None:
        threshold = _first_look_threshold(parsed, datetime.utcnow())

    fresh = [
        m for m in parsed
        # >=: время Graph с точностью до секунды — сообщение в ту же секунду,
        # что и watermark, иначе терялось; дубли отсекает not_seen по mid.
        if m["ts"] >= threshold and not_seen(db, connector.agent_config_id, m["mid"])
    ]
    inbound = [m for m in fresh if not m["own"] and (m["text"] or m["attachments"])]
    outbound = [m for m in fresh if m["own"] and (m["text"] or m["attachments"])]
    # Свои сообщения без mid в базе: эхо отправки агента (Composio не вернул
    # mid) получает mid, остальное написал владелец сам.
    outbound = [m for m in outbound if not _claim_agent_echo(db, connector.agent_config_id, conv_id, m)]

    now = datetime.utcnow()
    # «Отвечать через N секунд»: клиент ещё пишет — watermark не двигаем,
    # тред разберём в следующий тик. То же для совсем свежего «чужого»
    # исходящего: отправка агента могла ещё не записаться в базу.
    delay = agent_pause.reply_delay_seconds(connector)
    if inbound and (now - inbound[-1]["ts"]).total_seconds() < delay:
        # Опросим снова ровно к сроку, а не через целый интервал.
        schedule_due(connector.id, inbound[-1]["ts"] + timedelta(seconds=delay + 1))
        db.commit()
        return False
    pending_echo = [m for m in outbound if (now - m["ts"]).total_seconds() < OWNER_ECHO_GRACE_SECONDS]
    if pending_echo:
        schedule_due(connector.id, max(m["ts"] for m in pending_echo)
                     + timedelta(seconds=OWNER_ECHO_GRACE_SECONDS + 1))
        db.commit()
        return False

    # Watermark двигаем в любом случае — тред просмотрен.
    row.last_processed_at = newest_ts

    if not inbound and not outbound:
        db.commit()
        return False

    contact = _contact_for_row(db, connector, row, create=bool(inbound or outbound))

    # Сохраняем сообщения ДО запуска оркестратора. Исходящие владельца (из
    # приложения Instagram) — в тред и пауза агента с этим клиентом.
    for m in outbound:
        auto = _auto_own(db, connector.agent_config_id, conv_id, m, parsed)
        msg_row = ig.store_message(
            db, connector.agent_config_id, "outbound", _placeholder(m, processing=False),
            agent_contact_id=(contact.id if contact else None),
            ig_conversation_id=conv_id, ig_message_id=m["mid"], sent_at=m["ts"],
        )
        if msg_row is not None:
            msg_row.sent_by = "auto" if auto else "owner"
        if auto:
            logger.info(f"[IG-POLLER] conv {conv_id}: автоответ Instagram — бот не на паузе")
        elif contact is not None:
            agent_pause.on_owner_message(
                db, contact.id, agent_pause.owner_pause_minutes(connector), m["ts"],
            )
    stored = []
    for m in inbound:
        msg_row = ig.store_message(
            db, connector.agent_config_id, "inbound", _placeholder(m),
            agent_contact_id=(contact.id if contact else None),
            ig_conversation_id=conv_id, ig_message_id=m["mid"], sent_at=m["ts"],
        )
        stored.append((m, msg_row))
    db.commit()

    if not inbound or contact is None:
        return False
    age = now - inbound[-1]["ts"]
    if age > timedelta(hours=REPLY_WINDOW_HOURS):
        logger.warning(
            f"[IG-POLLER] conv {conv_id}: последнее сообщение клиента {int(age.total_seconds() // 3600)} ч назад — "
            f"окно ответа Instagram (24 ч) закрыто, сообщения сохранены в тред, бот не отвечает"
        )
        return False

    logger.info(
        f"[IG-POLLER] {len(inbound)} new message(s) in conv {conv_id} "
        f"(connector {connector.id}) → orchestrator"
    )
    if any(m["attachments"] for m in inbound):
        items = [(m, r.id) for m, r in stored]
        spawn(_process_media_and_dispatch(
            str(connector.agent_config_id), str(contact.id), items
        ))
    else:
        text_joined = "\n".join(m["text"] for m in inbound)
        spawn(handle_inbound_instagram(
            str(connector.agent_config_id), str(contact.id), text_joined
        ))
    return True


def _client_text(m) -> None:
    """Сообщение клиента: репост публикации / ответ на историю — к тексту; пустое неподдерживаемое — подсказка боту."""
    if m.get("_client_text"):
        return
    m["_client_text"] = True
    extra = m.get("extra") or ""
    if extra:
        m["text"] = (m["text"] + "\n" + extra) if m.get("text") else extra
    elif not m.get("text") and not m.get("attachments") and m.get("unsupported"):
        m["text"] = ig.UNSUPPORTED_NOTE


def _first_look_threshold(parsed, now: datetime) -> datetime:
    """
    С какого времени разбирать тред, который поллер видит впервые (нет watermark).

    Обычно — последний час (NEW_CONVERSATION_LOOKBACK_MINUTES): при подключении бот не
    бросается отвечать на всю старую переписку. Но если последним написал клиент и после
    него в треде нет ни одного нашего сообщения, берём весь этот «хвост» клиента, не старше
    UNANSWERED_LOOKBACK_HOURS: клиент ждёт ответа, а окно Instagram ещё открыто.
    parsed — старые → новые, у каждого уже есть m["own"].
    """
    base = now - timedelta(minutes=NEW_CONVERSATION_LOOKBACK_MINUTES)
    if not parsed or parsed[-1].get("own"):
        return base
    tail_start = None
    for m in reversed(parsed):
        if m.get("own"):
            break
        if m.get("text") or m.get("attachments"):
            tail_start = m["ts"]
    oldest_ok = now - timedelta(hours=UNANSWERED_LOOKBACK_HOURS)
    if tail_start is None or parsed[-1]["ts"] < oldest_ok:
        return base
    return min(base, max(tail_start, oldest_ok))


def _contact_for_row(db, connector, row, create: bool):
    """Карточка клиента треда: привязка → по igsid среди контактов агента → создать (create=True)."""
    from backend.models.agent_contact import AgentContact

    contact = None
    if row.agent_contact_id:
        contact = db.query(AgentContact).filter(AgentContact.id == row.agent_contact_id).first()
    if contact is None and row.igsid:
        contact = db.query(AgentContact).filter(
            AgentContact.agent_config_id == connector.agent_config_id,
            AgentContact.phone == f"ig:{row.igsid}",
        ).first()
    if contact is None and create and row.igsid:
        contact = AgentContact(
            agent_config_id=connector.agent_config_id,
            user_id=connector.user_id,
            phone=f"ig:{row.igsid}",
            name=(("@" + row.ig_username) if row.ig_username else "Instagram"),
            status="new",
            source="instagram",
        )
        db.add(contact)
        db.flush()
        logger.info(f"[IG-POLLER] 🆕 Создан AgentContact {contact.id} для IG {row.igsid}")
    if contact is not None and row.agent_contact_id is None:
        row.agent_contact_id = contact.id
    return contact


def _placeholder(m, processing: bool = True) -> str:
    """Тело сообщения до обработки вложений (текст + виды вложений)."""
    from backend.services.agent_media_service import KIND_LABELS
    parts = [m["text"]] if m["text"] else []
    for a in m.get("attachments") or []:
        label = KIND_LABELS.get(a.get("kind_hint") or "other", KIND_LABELS["other"])
        parts.append(label + (" (обрабатывается…)" if processing else ""))
    return "\n".join(parts)


async def _process_media_and_dispatch(agent_config_id: str, contact_id: str, items) -> None:
    """
    Фоном: скачать вложения входящих DM (CDN-ссылки Instagram), распознать
    (голос → Whisper, фото → OCR, документы → текст), подставить результат в
    сохранённые сообщения и отдать оркестратору. Как у Telegram-поллера: при
    неактивном агенте или без доступа кредиты не тратим.
    """
    from backend.core.config import settings
    from backend.models.agent_config import AgentConfig
    from backend.models.agent_instagram import AgentInstagramMessage
    from backend.models.user import User
    from backend.services import agent_media_service as media_svc
    from backend.services.agent_orchestrator import handle_inbound_instagram

    db = SessionLocal()
    parts = []
    try:
        agent = db.query(AgentConfig).filter(AgentConfig.id == agent_config_id).first()
        user = db.query(User).filter(User.id == agent.user_id).first() if agent else None
        allowed = bool(agent and agent.is_active and user)
        if allowed:
            try:
                allowed = user.has_agent_chat_access()
            except Exception:
                pass
        max_bytes = settings.AGENT_MEDIA_MAX_MB * 1024 * 1024

        for m, msg_row_id in items:
            if not m["attachments"]:
                parts.append(m["text"])
                continue
            if not allowed:
                plain = _placeholder(m, processing=False)
                parts.append(plain)
                db.query(AgentInstagramMessage).filter(
                    AgentInstagramMessage.id == msg_row_id
                ).update({"body": plain}, synchronize_session=False)
                db.commit()
                continue
            descr_prompt, descr_thread, first_file = [], [], None
            for a in m["attachments"]:
                try:
                    dl = await ig.download_attachment(a["url"], max_bytes)
                    file_row = await media_svc.process_inbound(
                        db,
                        user_id=user.id,
                        agent_config_id=agent.id,
                        agent_contact_id=contact_id,
                        channel="instagram",
                        external_message_id=m["mid"],
                        data=dl.get("data"),
                        filename=a.get("filename") or f"{a.get('kind_hint') or 'file'}",
                        mime=a.get("mime") or dl.get("mime"),
                        kind_hint=a.get("kind_hint"),
                        error=(None if dl.get("ok") else dl.get("error")),
                    )
                    first_file = first_file or file_row
                    descr_prompt.append(media_svc.describe_for_prompt(file_row))
                    descr_thread.append(media_svc.describe_for_prompt(file_row, preview_chars=500))
                except Exception as e:
                    logger.error(f"[IG-POLLER] attachment processing failed (mid {m['mid']}): {e}", exc_info=True)
                    try:
                        db.rollback()
                    except Exception:
                        pass
                    descr_prompt.append("📎 Вложение — не удалось обработать")
                    descr_thread.append("📎 Вложение — не удалось обработать")
            caption = f"\nПодпись клиента: {m['text']}" if m["text"] else ""
            parts.append("\n".join(descr_prompt) + caption)
            msg_row = db.query(AgentInstagramMessage).filter(AgentInstagramMessage.id == msg_row_id).first()
            if msg_row is not None:
                msg_row.body = "\n".join(descr_thread) + caption
                if first_file is not None:
                    msg_row.attachment_id = first_file.id
                db.commit()
    except Exception as e:
        logger.error(f"[IG-POLLER] media dispatch failed for agent {agent_config_id}: {e}", exc_info=True)
        if not parts:
            parts = [_placeholder(m, processing=False) for m, _ in items]
    finally:
        db.close()

    text_joined = "\n".join(p for p in parts if p)
    if text_joined:
        await handle_inbound_instagram(agent_config_id, contact_id, text_joined)


def _claim_agent_echo(db, agent_config_id, conv_id, m) -> bool:
    """
    Своё сообщение, которого нет в базе по mid, — это отправка агента, если
    рядом по времени есть outbound-строка агента без mid (Composio не всегда
    возвращает id). Строка получает mid; True — это эхо агента, не владелец.
    """
    from backend.models.agent_instagram import AgentInstagramMessage
    candidates = db.query(AgentInstagramMessage).filter(
        AgentInstagramMessage.agent_config_id == agent_config_id,
        AgentInstagramMessage.ig_conversation_id == conv_id,
        AgentInstagramMessage.direction == "outbound",
        AgentInstagramMessage.ig_message_id.is_(None),
        # sent_by не фильтруем: строка без id — всегда наша отправка (агент или
        # владелец из инбокса, ветка 0411-inbox); сообщения с телефона владельца
        # приходят уже с id и сюда не попадают.
        AgentInstagramMessage.created_at >= m["ts"] - timedelta(minutes=5),
        AgentInstagramMessage.created_at <= m["ts"] + timedelta(minutes=5),
    ).order_by(AgentInstagramMessage.created_at.asc()).all()
    if not candidates:
        return False
    same = [r for r in candidates if m["text"] and (r.body or "").strip() == m["text"]]
    row = (same or candidates)[0]
    row.ig_message_id = m["mid"]
    return True


def not_seen(db, agent_config_id, mid) -> bool:
    from backend.services import instagram_service as _ig
    return not _ig.message_exists(db, agent_config_id, mid)
