#!/usr/bin/env python3
"""
Почему бот не отвечает в Instagram — разбор из Render Shell (база только читается).

  python scripts/ig_why_silent.py                    # все подключённые Instagram
  python scripts/ig_why_silent.py --email owner@x.kg  # аккаунт владельца
  python scripts/ig_why_silent.py --client someuser   # один клиент по @username (без @ тоже можно)
  python scripts/ig_why_silent.py --no-live           # без запросов в Instagram, только база

Печатает по каждому подключению Instagram:
  1. строку коннектора (статус, последний опрос, ошибка опроса, свои id) и состояние в Composio;
  2. агента и владельца: агент включён, тариф с ботом, ключ OpenAI для старых агентов;
  3. ЖИВОЙ срез из Instagram (тем же путём, что поллер): свой аккаунт, список диалогов, последние
     сообщения каждого — кто написал (клиент / мы), и видел ли тред поллер;
  4. по каждому диалогу — карточку, паузу бота, разборы агента и вывод, на каком шаге ответ потерялся.
С --client диалог клиента ищется среди 100 самых свежих, которые отдаёт Instagram: не найден — значит он
в «Запросах» / «Скрытых запросах» и до бота не доходит (принять запрос в приложении Instagram).
Запросы в Instagram — только чтение (свой профиль, список диалогов, сообщения).
"""

import argparse
import asyncio
import os
import sys
from datetime import datetime, timedelta

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import backend.core.config  # noqa: E402,F401  — первым: иначе циклический импорт backend.db.session

from backend.db.session import SessionLocal  # noqa: E402
from backend.models.agent_call import AgentCall  # noqa: E402
from backend.models.agent_config import AgentConfig  # noqa: E402
from backend.models.agent_connector import AgentConnector  # noqa: E402
from backend.models.agent_contact import AgentContact  # noqa: E402
from backend.models.agent_instagram import AgentInstagramConversation as Conv, AgentInstagramMessage as M  # noqa: E402
from backend.models.user import User  # noqa: E402
from backend.services import agent_pause  # noqa: E402

WHO = {None: "бот", "owner": "ВЛАДЕЛЕЦ", "auto": "автоответ"}


def fmt(dt):
    return (dt + timedelta(hours=6)).strftime("%d.%m %H:%M:%S") if dt else "—"   # время Бишкека


def clip(text, n=100):
    return (text or "").replace("\n", " ⏎ ")[:n]


def agent_state(db, agent, user):
    out = []
    if agent is None:
        return ["агента нет (коннектор без агента)"]
    if not agent.is_active:
        out.append("АГЕНТ ВЫКЛЮЧЕН — бот не отвечает ни в одном канале")
    if user is None:
        out.append("владелец не найден")
        return out
    try:
        if not user.has_agent_chat_access():
            out.append("у владельца нет тарифа с ботом (подписка истекла / не оформлена) — сообщения пропускаются")
    except Exception as e:  # noqa: BLE001
        out.append(f"проверка тарифа упала: {e}")
    if not getattr(agent, "uses_hardcoded_prompt", False) and not user.openai_api_key:
        out.append("старый агент без ключа OpenAI владельца — сообщения пропускаются")
    return out


async def live_view(connector, client_filter, limit):
    """Тот же путь, что поллер: свой аккаунт → диалоги → сообщения. Возвращает (строки, {conv_id: parsed})."""
    from backend.core import instagram_poller as P
    from backend.services import composio_service
    from backend.services import instagram_service as ig

    lines, by_conv = [], {}
    uid = connector.composio_user_id or f"agent_{connector.agent_config_id}"
    try:
        st = await composio_service.connection_state(uid, "instagram")
        lines.append(f"Composio: {st}")
    except Exception as e:  # noqa: BLE001
        lines.append(f"Composio: проверка состояния упала: {e}")
    me = await ig.get_me(uid)
    lines.append(f"Свой аккаунт (GET_USER_INFO): ok={me.get('ok')} username=@{me.get('username')} ids={me.get('ids')} "
                 f"ошибка={me.get('error') or '—'}")
    own_ids = set(me.get("ids") or []) | {x.strip() for x in (connector.external_account_id or "").split(",") if x.strip()}
    own_user = (me.get("username") or (connector.connected_email or "").lstrip("@") or "").lower()
    convs = await ig.list_conversations(uid, limit=20)
    if not convs.get("ok"):
        lines.append(f"СПИСОК ДИАЛОГОВ НЕ ПОЛУЧЕН: {convs.get('error')}")
        lines.append("   → поллер не видит ни одного сообщения. Причина выше; обычно — переподключить Instagram "
                     "и на шаге входа разрешить сообщения (аккаунт Бизнес или Автор).")
        return lines, by_conv
    items = convs.get("conversations") or []
    lines.append(f"Диалогов в Instagram (первые 20 по свежести): {len(items)}")
    if not items:
        lines.append("   → Instagram отдал ПУСТОЙ список. Если в приложении есть свежие сообщения (в т.ч. в «Запросах») — "
                     "у подключения нет доступа к переписке: переподключить и разрешить сообщения.")
    async def _show(conv, only_client=True):
        cid = str(conv.get("id") or "")
        res = await ig.list_messages(uid, cid, limit=8)
        if not res.get("ok"):
            lines.append(f" • {cid[:24]}…  сообщения не получены: {clip(str(res.get('error')), 160)}")
            return
        parsed = P._parse_messages(res.get("messages", []))
        for m in parsed:
            m["own"] = P._is_own(m, own_ids, own_user)
            if not m["own"]:
                P._client_text(m)
        peer = next((m.get("from_username") for m in reversed(parsed) if not m["own"]), None)
        if only_client and client_filter and (peer or "").lower() != client_filter:
            return
        by_conv[cid] = parsed
        lines.append(f" • диалог {cid[:24]}…  клиент=@{peer or '?'}  обновлён={fmt(ig.parse_ig_time(conv.get('updated_time')))}")
        for m in parsed[-4:]:
            who = "мы" if m["own"] else "КЛИЕНТ"
            kind = " +вложение" if m["attachments"] else ""
            lines.append(f"      {fmt(m['ts'])} {who:6}{kind}: {clip(m['text'], 90) or '(пусто)'}")

    for conv in items[:limit]:
        await _show(conv)

    if not client_filter:
        lines.append("   → Клиент написал, а его диалога в этом списке нет? Проверьте его отдельно: "
                     "python scripts/ig_why_silent.py --client <username>")
    elif not by_conv:
        # Клиента нет среди первых диалогов — ищем глубже: отдаёт ли Instagram его диалог вообще.
        hit = await ig.find_thread(uid, client_filter, own_ids, own_user, max_threads=100)
        if hit.get("found"):
            lines.append(f"Диалог @{client_filter} найден глубже в списке (просмотрено {hit['scanned']}):")
            await _show(hit["found"], only_client=False)
        else:
            span = ""
            if hit.get("newest"):
                span = f" (самый свежий — {fmt(hit['newest'])}, самый старый — {fmt(hit.get('oldest'))})"
            lines.append(f"ДИАЛОГА С @{client_filter} НЕТ среди {hit.get('scanned', 0)} диалогов, которые Instagram "
                         f"отдаёт по API{span}.")
            if hit.get("error"):
                lines.append(f"   (список оборвался с ошибкой: {clip(str(hit['error']), 160)})")
            lines.append("   → Если клиент писал недавно — Instagram этот диалог по API не отдаёт: так бывает с "
                         "«Запросами» и особенно со «Скрытыми запросами» (фильтр спама). Бот его не видит и "
                         "ответить не может — дело не в боте, а в папке Instagram.")
            lines.append("   → Сейчас: в приложении Instagram откройте запрос и примите его (или перенесите в "
                         "«Основные» / «Общие»). Со следующего опроса бот увидит диалог и ответит, если с "
                         "последнего сообщения клиента прошло меньше 24 ч.")
            lines.append("   → Проверьте и username: он пишется без @, как в профиле клиента.")
    return lines, by_conv


def local_view(db, connector, conv_id, parsed, now):
    """Что поллер и бот сделали с этим диалогом и почему мог не ответить."""
    lines, reasons = [], []
    row = db.query(Conv).filter(Conv.agent_config_id == connector.agent_config_id,
                                Conv.ig_conversation_id == conv_id).first()
    last_client = next((m for m in reversed(parsed or []) if not m["own"]), None)
    last_any = parsed[-1] if parsed else None
    if row is None:
        lines.append("   в базе: тред ещё НЕ видели")
        if last_client and last_any is last_client:
            if (now - last_client["ts"]) > timedelta(hours=24):
                reasons.append("клиент написал больше суток назад — окно ответа Instagram закрыто, бот ответить не может")
            else:
                reasons.append("поллер ещё не дошёл до треда (или опрос падает — см. ошибку коннектора); после "
                               "правки 03.12.2026 неотвеченный клиент за последние 23 ч будет подхвачен")
        return lines, reasons
    lines.append(f"   в базе: watermark={fmt(row.last_processed_at)} igsid={row.igsid} @{row.ig_username} "
                 f"карточка={row.agent_contact_id}")
    if last_client and row.last_processed_at and last_client["ts"] > row.last_processed_at:
        reasons.append("последнее сообщение клиента новее watermark — поллер его ещё не разобрал "
                       "(клиент ещё пишет / опрос не успел / опрос падает)")
    contact = db.query(AgentContact).filter(AgentContact.id == row.agent_contact_id).first() if row.agent_contact_id else None
    if contact is None:
        reasons.append("у треда нет карточки клиента — бот не запускался")
        return lines, reasons
    lines.append(f"   карточка: {contact.name!r} {contact.phone} этап={contact.status} "
                 f"пауза до={fmt(contact.ai_paused_until)} ({contact.ai_pause_reason or '—'})")
    if agent_pause.is_paused(contact):
        reasons.append(f"бот на ПАУЗЕ с этим клиентом ({contact.ai_pause_reason}) до {fmt(contact.ai_paused_until)} — "
                       "сообщения только записываются. owner_message = вы ответили сами из Instagram; spam / "
                       "stop_word / reply_limit / intimate — бот сам выключился в чате")
    msgs = (db.query(M).filter(M.agent_contact_id == contact.id).order_by(M.created_at.desc()).limit(8).all())[::-1]
    for m in msgs:
        who = "КЛИЕНТ" if m.direction == "inbound" else WHO.get(m.sent_by, m.sent_by)
        lines.append(f"      база {fmt(m.sent_at or m.created_at)} {who:9}: {clip(m.body, 90)}")
    calls = (db.query(AgentCall).filter(AgentCall.agent_contact_id == contact.id)
             .order_by(AgentCall.created_at.desc()).limit(5).all())
    for c in calls:
        log = c.postcall_log or {}
        tools = [t.get("tool") for t in (log.get("tool_calls") or []) if isinstance(t, dict)]
        lines.append(f"      разбор {fmt(c.created_at)} {log.get('call_direction') or c.direction} статус={c.status} "
                     f"ошибка={log.get('error') or '—'} предупр.={log.get('warning') or '—'} инструменты={tools}")
    last_in = next((m for m in reversed(msgs) if m.direction == "inbound"), None)
    if last_in is not None:
        answered = any(m.direction == "outbound" and m.created_at > last_in.created_at for m in msgs)
        ran = [c for c in calls if c.created_at >= last_in.created_at - timedelta(seconds=5)]
        if not answered and not agent_pause.is_paused(contact):
            if not ran:
                reasons.append("сообщение сохранено, но разбор не запускался — агент выключен / нет тарифа / "
                               "сработала защита (стоп-слова, интим, «не пишите», лимит ответов) — см. логи [AGENT-IG], [INBOUND-GUARD]")
            for c in ran:
                log = c.postcall_log or {}
                errs = [str(t.get("result", {}).get("error"))[:160] for t in (log.get("tool_calls") or [])
                        if isinstance(t, dict) and str(t.get("tool", "")).startswith("instagram_send")
                        and isinstance(t.get("result"), dict) and not t["result"].get("ok", True)]
                if errs:
                    reasons.append("бот пытался ответить, Instagram отказал: " + " | ".join(errs))
                elif log.get("error"):
                    reasons.append(f"разбор упал: {str(log['error'])[:200]}")
                elif log.get("warning") == "no_reply_to_client":
                    reasons.append("модель разобрала сообщение, но не отправила ответ (warning no_reply_to_client)")
    return lines, reasons


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--email", help="email владельца кабинета")
    ap.add_argument("--client", help="@username клиента в Instagram")
    ap.add_argument("--limit", type=int, default=10, help="сколько диалогов смотреть вживую")
    ap.add_argument("--no-live", action="store_true", help="без запросов в Instagram")
    a = ap.parse_args()
    client_filter = (a.client or "").lstrip("@").lower() or None
    now = datetime.utcnow()
    db = SessionLocal()
    try:
        q = db.query(AgentConnector).filter(AgentConnector.toolkit == "instagram")
        if a.email:
            owner = db.query(User).filter(User.email == a.email.strip().lower()).first()
            if owner is None:
                print("Владелец с таким email не найден")
                return 2
            q = q.filter(AgentConnector.user_id == owner.id)
        connectors = q.order_by(AgentConnector.updated_at.desc()).all()
        if not connectors:
            print("Подключений Instagram нет (agent_connectors.toolkit='instagram').")
            return 1
        from backend.core import instagram_poller as P
        print(f"Поллер: опрос раз в {P.CHECK_INTERVAL_SECONDS} с, новых тредов — за {P.NEW_CONVERSATION_LOOKBACK_MINUTES} мин "
              f"(неотвеченный клиент — за {getattr(P, 'UNANSWERED_LOOKBACK_HOURS', '—')} ч)")
        for conn in connectors:
            agent = db.query(AgentConfig).filter(AgentConfig.id == conn.agent_config_id).first()
            user = db.query(User).filter(User.id == conn.user_id).first()
            print("=" * 90)
            print(f"Коннектор {conn.id}  @{(conn.connected_email or '?').lstrip('@')}  статус={conn.status}  "
                  f"агент={getattr(agent, 'name', '?')} ({conn.agent_config_id})  владелец={getattr(user, 'email', '?')}")
            print(f"   последний опрос={fmt(conn.last_poll_at)}  ошибка опроса={conn.last_error or '—'}  "
                  f"свои id={conn.external_account_id or '—'}  отвечать через={agent_pause.reply_delay_seconds(conn)} с  "
                  f"пауза после владельца={agent_pause.owner_pause_minutes(conn)} мин")
            if conn.status != "connected":
                print("   → СТАТУС НЕ connected: поллер этот коннектор не опрашивает. Переподключите Instagram в кабинете.")
            elif conn.last_poll_at and (now - conn.last_poll_at) > timedelta(minutes=5) and conn.last_poll_at < now:
                print(f"   → последний опрос {int((now - conn.last_poll_at).total_seconds() // 60)} мин назад — поллер не "
                      "работает (смотреть логи [IG-POLLER] на Render: «Instagram connector not configured» / tick error)")
            for r in agent_state(db, agent, user):
                print("   → " + r)
            by_conv = {}
            if not a.no_live:
                lines, by_conv = asyncio.run(live_view(conn, client_filter, a.limit))
                print("-- вживую из Instagram:")
                for ln in lines:
                    print("   " + ln)
            convs = list(by_conv.items())
            if a.no_live:
                rows = (db.query(Conv).filter(Conv.agent_config_id == conn.agent_config_id)
                        .order_by(Conv.updated_at.desc()).limit(a.limit).all())
                if client_filter:
                    rows = [r for r in rows if (r.ig_username or "").lower() == client_filter]
                convs = [(r.ig_conversation_id, None) for r in rows]
            for cid, parsed in convs:
                print(f"-- диалог {cid[:24]}…")
                lines, reasons = local_view(db, conn, cid, parsed, now)
                for ln in lines:
                    print(ln)
                for r in reasons or ["явной причины не видно (бот ответил или клиент не писал последним)"]:
                    print("   • " + r)
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
