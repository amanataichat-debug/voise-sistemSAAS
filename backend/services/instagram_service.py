"""
Instagram Service — обмен DM через коннектор Composio (toolkit INSTAGRAM).

Тонкая обёртка над composio_service.execute() + работа с локальной историей
переписки (agent_instagram_conversations / agent_instagram_messages).

Ограничения Instagram Messaging API, которые здесь учитываются:
  • писать первым нельзя — только отвечать в уже существующем DM-треде;
  • действует 24-часовое окно: вне его отправка падает (error_subcode 2534022);
  • только Business/Creator-аккаунты.

Входящие забирает поллер backend/core/instagram_poller.py (у тулкита нет
триггеров — только polling через LIST_ALL_CONVERSATIONS / LIST_ALL_MESSAGES).
"""

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from backend.core.logging import get_logger
from backend.services import composio_service

logger = get_logger(__name__)

# Анти-спам: максимум исходящих Instagram-сообщений с одного агента в час.
IG_SEND_HOURLY_LIMIT = 120  # только ответы: первым в Instagram писать нельзя


def is_configured() -> bool:
    """True, если Composio настроен и у Instagram задан auth_config."""
    return composio_service.is_configured() and composio_service.toolkit_available("instagram")


def connector_for_agent(db, agent_config_id):
    """Строка подключённого Instagram-коннектора агента (или None)."""
    from backend.models.agent_connector import AgentConnector
    return db.query(AgentConnector).filter(
        AgentConnector.agent_config_id == agent_config_id,
        AgentConnector.toolkit == "instagram",
        AgentConnector.status == "connected",
    ).first()


def connected(db, agent_config_id) -> bool:
    return connector_for_agent(db, agent_config_id) is not None


# ============================================================================
# GRAPH API ЧЕРЕЗ COMPOSIO
# ============================================================================

def _data_dict(result: Dict[str, Any]) -> Dict[str, Any]:
    """
    Достать полезные данные из ответа composio_service.execute().
    Поле data по контракту Composio — строка/объект; нормализуем к dict.
    """
    data = result.get("data")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except Exception:
            return {}
    return data if isinstance(data, dict) else {}


def _inner_list(data: Dict[str, Any]) -> List[dict]:
    """
    Развернуть двойную обёртку списковых ответов Graph/Composio:
    {'data': {'data': [...], 'paging': ...}} либо сразу {'data': [...]}.
    """
    inner = data.get("data")
    if isinstance(inner, dict):
        inner = inner.get("data")
    return inner if isinstance(inner, list) else []


def parse_ig_time(value) -> Optional[datetime]:
    """created_time/updated_time Graph API (ISO, '+0000') → naive UTC datetime."""
    if not value:
        return None
    s = str(value).strip()
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        elif len(s) >= 5 and (s[-5] in "+-") and s[-3] != ":":
            s = s[:-2] + ":" + s[-2:]  # +0000 → +00:00
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        return None


async def get_me(composio_user_id: str) -> Dict[str, Any]:
    """
    Свой IG-аккаунт: {ok, id, ids, username}.

    У Instagram API два id одного аккаунта: `id` (app-scoped) и `user_id`
    (professional account id) — в сообщениях DM `from.id` своего аккаунта
    совпадает со ВТОРЫМ. Раньше брался только `id`, свои сообщения не
    узнавались: ответы владельца клиентам считались сообщениями клиента, все
    треды склеивались в одну карточку с именем своего аккаунта, агент
    отвечал «сам себе» (05.11.2026). Поэтому возвращаем все id.
    """
    res = await composio_service.execute(
        "INSTAGRAM_GET_USER_INFO", {"ig_user_id": "me", "fields": "id,user_id,username"},
        composio_user_id,
    )
    if not res.get("ok"):
        res = await composio_service.execute(
            "INSTAGRAM_GET_USER_INFO", {"ig_user_id": "me"}, composio_user_id
        )
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error")}
    d = _data_dict(res)
    body = d.get("data") if isinstance(d.get("data"), dict) else d
    ids = []
    for key in ("user_id", "id", "ig_id", "instagram_business_account_id"):
        val = body.get(key)
        if isinstance(val, dict):
            val = val.get("id")
        if val and str(val) not in ids:
            ids.append(str(val))
    return {
        "ok": bool(ids),
        "id": ids[0] if ids else "",
        "ids": ids,
        "username": body.get("username"),
        "error": None if ids else "no id in INSTAGRAM_GET_USER_INFO",
    }


async def list_conversations(composio_user_id: str, limit: int = 20) -> Dict[str, Any]:
    """DM-треды аккаунта: {ok, conversations: [{id, updated_time}]}."""
    res = await composio_service.execute(
        "INSTAGRAM_LIST_ALL_CONVERSATIONS",
        {"platform": "instagram", "limit": limit},
        composio_user_id,
    )
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "conversations": []}
    return {"ok": True, "conversations": _inner_list(_data_dict(res))}


# Участники диалога — чтобы найти клиента по @username без запроса сообщений каждого треда.
# Composio не принял fields у LIST_ALL_CONVERSATIONS → больше не просим (смотрим отправителей сообщений).
CONV_FIELDS = "id,updated_time,participants"
_CONV_FIELDS_OK = True


def _next_cursor(data: Dict[str, Any], full_page: bool) -> Optional[str]:
    """Курсор следующей страницы Graph: paging.cursors.after, если страница не последняя."""
    for box in (data.get("data"), data):
        if not isinstance(box, dict):
            continue
        paging = box.get("paging")
        if not isinstance(paging, dict):
            continue
        after = (paging.get("cursors") or {}).get("after")
        if after and (paging.get("next") or full_page):
            return str(after)
    return None


async def list_conversations_page(composio_user_id: str, limit: int = 50, after: Optional[str] = None,
                                  with_participants: bool = False) -> Dict[str, Any]:
    """Одна страница диалогов: {ok, conversations, after} (after — курсор следующей или None)."""
    global _CONV_FIELDS_OK
    args: Dict[str, Any] = {"platform": "instagram", "limit": limit}
    if after:
        args["after"] = after
    res = None
    if with_participants and _CONV_FIELDS_OK:
        res = await composio_service.execute(
            "INSTAGRAM_LIST_ALL_CONVERSATIONS", dict(args, fields=CONV_FIELDS), composio_user_id
        )
    if not res or not res.get("ok"):
        fields_failed = res is not None
        res = await composio_service.execute("INSTAGRAM_LIST_ALL_CONVERSATIONS", args, composio_user_id)
        if fields_failed and res.get("ok"):
            _CONV_FIELDS_OK = False
    if not res.get("ok"):
        return {"ok": False, "error": res.get("error"), "conversations": [], "after": None}
    data = _data_dict(res)
    items = _inner_list(data)
    return {"ok": True, "conversations": items, "after": _next_cursor(data, len(items) >= limit)}


def conversation_usernames(conv: Dict[str, Any]) -> List[str]:
    """@username участников диалога из поля participants (нижний регистр), если API его отдал."""
    part = conv.get("participants")
    if isinstance(part, dict):
        part = part.get("data")
    out = []
    for p in part if isinstance(part, list) else []:
        name = (p or {}).get("username") if isinstance(p, dict) else None
        if name:
            out.append(str(name).lstrip("@").lower())
    return out


async def find_thread(composio_user_id: str, username: str, own_ids, own_username: str = "",
                      max_threads: int = 100, page_size: int = 50) -> Dict[str, Any]:
    """
    Есть ли диалог с @username среди max_threads самых свежих, которые Instagram отдаёт по API.

    Нужен, чтобы отличить «бот не ответил» от «Instagram этот диалог не отдаёт вовсе»: новые
    клиенты, которые не подписаны на аккаунт, попадают в «Запросы» / «Скрытые запросы», и после
    переноса в «Основные» / «Общие» бот их видит (владелец, 03.12.2026). Только чтение.
    → {ok, found (диалог или None), scanned, newest, oldest, error}
    """
    import asyncio

    target = (username or "").lstrip("@").lower()
    own = {str(x) for x in (own_ids or []) if x}
    own_username = (own_username or "").lstrip("@").lower()
    out: Dict[str, Any] = {"ok": True, "found": None, "scanned": 0, "newest": None, "oldest": None, "error": None}
    unnamed, after = [], None
    while out["scanned"] < max_threads:
        page = await list_conversations_page(
            composio_user_id, min(page_size, max_threads - out["scanned"]), after, with_participants=True
        )
        if not page.get("ok"):
            out["ok"] = out["scanned"] > 0
            out["error"] = page.get("error")
            break
        items = page.get("conversations") or []
        for conv in items:
            out["scanned"] += 1
            t = parse_ig_time(conv.get("updated_time"))
            if t:
                out["newest"] = max(out["newest"] or t, t)
                out["oldest"] = min(out["oldest"] or t, t)
            names = conversation_usernames(conv)
            if names:
                if target in names:
                    out["found"] = conv
                    return out
            else:
                unnamed.append(conv)
        after = page.get("after")
        if not items or not after:
            break

    if not unnamed:
        return out
    # API не отдал участников — клиента узнаём по отправителю / адресату последних сообщений.
    sem = asyncio.Semaphore(4)

    async def _peer(conv) -> str:
        async with sem:
            res = await list_messages(composio_user_id, str(conv.get("id") or ""), limit=5)
        for m in res.get("messages") or []:
            frm = m.get("from") or {}
            mine = str(frm.get("id") or "") in own or (frm.get("username") or "").lower() == own_username
            if not mine and frm.get("username"):
                return str(frm["username"]).lower()
            if mine:
                to = (m.get("to") or {}).get("data") or []
                for p in to:
                    if isinstance(p, dict) and p.get("username"):
                        return str(p["username"]).lower()
        return ""

    peers = await asyncio.gather(*[_peer(c) for c in unnamed], return_exceptions=True)
    for conv, peer in zip(unnamed, peers):
        if peer == target:
            out["found"] = conv
            break
    return out


async def list_messages(composio_user_id: str, conversation_id: str, limit: int = 15) -> Dict[str, Any]:
    """
    Сообщения треда (новые первыми у Graph): {ok, messages: [...]}.
    Каждый элемент best-effort: {id, created_time, from:{id,username}, message}.
    """
    global _FIELDS_LEVEL
    res = None
    # Поля по убыванию: с репостами и историями → прежние → без fields (старые версии тулза).
    # Отказ уровня запоминаем, чтобы не тратить лишний запрос на каждый тред каждый тик.
    for level in range(_FIELDS_LEVEL, len(MESSAGE_FIELDS_LADDER)):
        args = {"conversation_id": conversation_id, "limit": limit}
        if MESSAGE_FIELDS_LADDER[level]:
            args["fields"] = MESSAGE_FIELDS_LADDER[level]
        res = await composio_service.execute("INSTAGRAM_LIST_ALL_MESSAGES", args, composio_user_id)
        if res.get("ok"):
            if level != _FIELDS_LEVEL:
                logger.warning(f"[IG] LIST_ALL_MESSAGES не принял поля уровня {_FIELDS_LEVEL} — дальше уровень {level}")
                _FIELDS_LEVEL = level
            break
    if not res or not res.get("ok"):
        return {"ok": False, "error": (res or {}).get("error"), "messages": []}
    return {"ok": True, "messages": _inner_list(_data_dict(res))}


# Поля сообщения Graph API: attachments — голосовые/фото/файлы клиента; shares — клиент переслал
# публикацию или рилс; story — ответ на историю или упоминание в истории. Без shares/story такое
# сообщение (частое у клиентов из рекламы: «вот это сколько стоит?» + репост) приходило пустым и
# бот его пропускал (03.12.2026).
MESSAGE_FIELDS = "id,created_time,from,to,message,attachments,shares,story,is_unsupported"
MESSAGE_FIELDS_LADDER = (MESSAGE_FIELDS, "id,created_time,from,to,message,attachments,is_unsupported", None)
_FIELDS_LEVEL = 0


UNSUPPORTED_NOTE = ("[Клиент прислал вложение, которое Instagram не отдаёт (стикер, рилс или другой формат) — "
                    "вежливо попроси написать вопрос словами]")


def message_extras_text(message: dict) -> str:
    """Репост публикации, ответ на историю, упоминание → строки контекста для бота.

    Пусто, если ничего такого в сообщении нет. Ссылки Instagram (lookaside) живут недолго, поэтому
    в текст кладём только постоянную ссылку на публикацию, если она есть. Неподдерживаемое вложение
    (is_unsupported) сюда не входит — см. UNSUPPORTED_NOTE, его ставит поллер, только если в
    сообщении клиента нет ни текста, ни вложений.
    """
    parts = []
    shares = message.get("shares")
    if isinstance(shares, dict):
        shares = shares.get("data")
    for s in shares or []:
        if isinstance(s, dict):
            link = s.get("link") or s.get("url") or ""
            parts.append("[Клиент переслал публикацию Instagram" + (f": {link}" if link.startswith("http") and
                         "lookaside" not in link else "") + "]")
    story = message.get("story")
    if isinstance(story, dict):
        if story.get("reply_to"):
            parts.append("[Клиент ответил на вашу историю в Instagram]")
        elif story.get("mention"):
            parts.append("[Клиент упомянул вас в своей истории Instagram]")
    return "\n".join(parts)


def parse_attachments(message: dict) -> List[Dict[str, Any]]:
    """
    Вложения сообщения Graph API → [{url, mime, filename, kind_hint}].
    Instagram отдаёт их как attachments.data[] с image_data / video_data /
    audio_data / file_url (CDN-ссылки, живут ограниченное время — качаем сразу).
    """
    att = message.get("attachments")
    if isinstance(att, dict):
        att = att.get("data")
    out = []
    for a in att or []:
        if not isinstance(a, dict):
            continue
        mime = a.get("mime_type")
        name = a.get("name")
        url, hint = None, None
        for key, kind in (("audio_data", "voice"), ("video_data", "video"), ("image_data", "image")):
            block = a.get(key)
            if isinstance(block, dict) and block.get("url"):
                url, hint = block["url"], kind
                break
        if not url:
            payload = a.get("payload") if isinstance(a.get("payload"), dict) else {}
            url = a.get("file_url") or payload.get("url")
            t = (a.get("type") or "").lower()
            hint = {"audio": "voice", "image": "image", "video": "video", "file": None}.get(t)
        if not url:
            continue
        if hint == "voice" and mime and mime.startswith("video/"):
            mime = "audio/mp4"  # голосовые IG приходят mp4-контейнером
        out.append({"url": url, "mime": mime, "filename": name, "kind_hint": hint})
    return out


async def download_attachment(url: str, max_bytes: int) -> Dict[str, Any]:
    """Скачать вложение по CDN-ссылке: {ok, data, mime} или {ok: False, error}."""
    import httpx
    try:
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    return {"ok": False, "error": "download_failed"}
                length = int(resp.headers.get("content-length") or 0)
                if length and length > max_bytes:
                    return {"ok": False, "error": "file_too_large"}
                buf = bytearray()
                async for chunk in resp.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > max_bytes:
                        return {"ok": False, "error": "file_too_large"}
                return {"ok": True, "data": bytes(buf), "mime": resp.headers.get("content-type")}
    except Exception as e:
        logger.warning(f"[IG] attachment download failed: {type(e).__name__}: {e}")
        return {"ok": False, "error": "download_failed"}


async def send_text(composio_user_id: str, recipient_igsid: str, text: str) -> Dict[str, Any]:
    """
    Отправить текстовое DM. Возвращает {ok, message_id?} либо {ok:False, error}.
    Отправка возможна только в существующий тред и в 24-часовом окне.
    """
    res = await composio_service.execute(
        "INSTAGRAM_SEND_TEXT_MESSAGE",
        {"recipient_id": str(recipient_igsid), "text": text},
        composio_user_id,
    )
    if not res.get("ok"):
        return {"ok": False, "error": _human_send_error(res.get("error"))}
    d = _data_dict(res)
    body = d.get("data") if isinstance(d.get("data"), dict) else d
    return {"ok": True, "message_id": body.get("message_id") or body.get("mid")}


async def send_image(composio_user_id: str, recipient_igsid: str, image_url: str) -> Dict[str, Any]:
    """
    Отправить картинку DM по публичной ссылке (Instagram сам её скачивает).
    Документы и аудио Composio-тулкит отправлять не умеет — для них агент
    шлёт ссылку текстом (agent_tools.fn_instagram_send_file).
    """
    res = await composio_service.execute(
        "INSTAGRAM_SEND_IMAGE",
        {"recipient_id": str(recipient_igsid), "image_url": image_url},
        composio_user_id,
    )
    if not res.get("ok"):
        return {"ok": False, "error": _human_send_error(res.get("error"))}
    d = _data_dict(res)
    body = d.get("data") if isinstance(d.get("data"), dict) else d
    return {"ok": True, "message_id": body.get("message_id") or body.get("mid")}


def _human_send_error(error) -> str:
    """Человекочитаемая причина отказа отправки для оркестратора/UI."""
    s = str(error or "")
    if "2534022" in s or "window" in s.lower():
        return ("Окно ответа Instagram (24 часа) закрыто — написать клиенту "
                "можно только после его нового сообщения.")
    if "not_configured" in s:
        return "Коннектор Instagram не настроен на сервере."
    return s or "Не удалось отправить сообщение в Instagram."


# ============================================================================
# ЛОКАЛЬНАЯ ИСТОРИЯ ПЕРЕПИСКИ
# ============================================================================

def store_message(db, agent_config_id, direction: str, body: str,
                  agent_contact_id=None, ig_conversation_id: Optional[str] = None,
                  ig_message_id: Optional[str] = None, sent_at: Optional[datetime] = None,
                  attachment_id=None):
    """Сохранить сообщение в тред (без commit — коммитит вызывающий)."""
    from backend.models.agent_instagram import AgentInstagramMessage
    msg = AgentInstagramMessage(
        agent_config_id=agent_config_id,
        agent_contact_id=agent_contact_id,
        ig_conversation_id=ig_conversation_id,
        ig_message_id=(str(ig_message_id) if ig_message_id else None),
        direction=direction,
        body=body or "",
        sent_at=sent_at,
        attachment_id=attachment_id,
    )
    db.add(msg)
    return msg


def message_exists(db, agent_config_id, ig_message_id) -> bool:
    """Дедупликация поллера по mid Graph API."""
    from backend.models.agent_instagram import AgentInstagramMessage
    if not ig_message_id:
        return False
    return db.query(AgentInstagramMessage.id).filter(
        AgentInstagramMessage.agent_config_id == agent_config_id,
        AgentInstagramMessage.ig_message_id == str(ig_message_id),
    ).first() is not None


def get_thread(db, agent_contact_id, limit: int = 30) -> list:
    """Переписка с контактом (старые → новые) для карточки/контекста."""
    from backend.models.agent_instagram import AgentInstagramMessage
    rows = (
        db.query(AgentInstagramMessage)
        .filter(AgentInstagramMessage.agent_contact_id == agent_contact_id)
        .order_by(AgentInstagramMessage.created_at.desc())
        .limit(limit)
        .all()
    )
    return list(reversed(rows))


def conversation_for_contact(db, agent_config_id, agent_contact_id):
    """DM-тред контакта у этого агента (или None) — для отправки ответа."""
    from backend.models.agent_instagram import AgentInstagramConversation
    return db.query(AgentInstagramConversation).filter(
        AgentInstagramConversation.agent_config_id == agent_config_id,
        AgentInstagramConversation.agent_contact_id == agent_contact_id,
    ).order_by(AgentInstagramConversation.updated_at.desc()).first()
