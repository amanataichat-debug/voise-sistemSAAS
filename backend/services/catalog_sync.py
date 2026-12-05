"""
Меню (каталог) обновляется само по ссылке на Google Таблицу (05.12.2026, суши-доставка «Суши Юми»).

Владелец: «меню на сайте и в таблице меняется, а агент продаёт по старому». Раньше таблицу загружали руками
(«Загрузить меню» → ссылка) — один раз. Теперь при загрузке по ссылке можно включить «Обновлять само»:
ссылка запоминается в agent_configs.catalog_sync, и раз в CATALOG_SYNC_MINUTES (по умолчанию 60) фоновый тик
(weekly_jobs, главный воркер) читает таблицу заново:

  * цены, описания, наличие и разделы — как в таблице;
  * колонка «Стоп-лист» / «Стоп» (любая отметка: да, +, x, стоп) — позиция «нет в наличии», агент её не продаёт;
  * строку убрали из таблицы — позиция выключается (не удаляется: вернули строку — включится);
  * позиции, добавленные в кабинете руками, не трогаются (только загруженные из таблицы).

Таблица должна быть открыта «Все, у кого есть ссылка» (или выдан доступ служебному аккаунту Google, если он
настроен на сервере). Сбой (закрыли доступ, нет колонки «Название») — в catalog_sync.error, меню не трогается;
владелец видит причину в окне загрузки меню.
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

SYNC_MINUTES = max(15, int(os.getenv("CATALOG_SYNC_MINUTES", "60") or 60))
MAX_PER_TICK = 20


def _now() -> datetime:
    return datetime.now(timezone.utc)


def state(agent) -> Dict[str, Any]:
    cur = getattr(agent, "catalog_sync", None)
    return dict(cur) if isinstance(cur, dict) else {}


def public_state(agent) -> Dict[str, Any]:
    s = state(agent)
    return {"on": bool(s.get("on")), "url": s.get("url") or "", "last_at": s.get("last_at"),
            "last_result": s.get("last_result"), "error": s.get("error"), "minutes": SYNC_MINUTES}


def save(agent, url: Optional[str], on: bool) -> Dict[str, Any]:
    s = state(agent)
    if url:
        s["url"] = str(url).strip()[:2000]
    s["on"] = bool(on and s.get("url"))
    if not s["on"]:
        s.pop("error", None)
    agent.catalog_sync = s
    return public_state(agent)


def _remember_collections(agent, products) -> None:
    cur = list(getattr(agent, "catalog_collections", None) or [])
    for p in products:
        n = " ".join(str(p.get("collection") or "").split())[:120]
        if n and n not in cur:
            cur.append(n)
    agent.catalog_collections = cur[:100]


def sync_one(db, agent) -> Dict[str, Any]:
    """Прочитать таблицу по сохранённой ссылке и обновить меню. Возвращает итог (created/updated/hidden/total)
    или {"error": …}. Пишет итог в catalog_sync и коммитит."""
    from backend.services import sheets_leads
    s = state(agent)
    url = s.get("url")
    if not url:
        return {"error": "Ссылка на таблицу не сохранена"}
    try:
        # Тот же разбор, что ручная загрузка в каталоге (services/catalog_import.py): лист из ссылки (gid)
        # или вся таблица, строка подписей, разделы-заголовки → коллекции; закрытая таблица — служебный аккаунт.
        from backend.services import catalog_import
        _title, sheets = catalog_import.fetch_google(url)
        products = catalog_import.parse_sheets(sheets)["products"]
        result = sheets_leads.import_catalog(db, agent, agent.user_id, products, hide_missing=True)
        _remember_collections(agent, products)
        s.update({"last_at": _now().isoformat(), "last_result": {**result, "total": len(products)}})
        s.pop("error", None)
        agent.catalog_sync = s
        db.commit()
        try:
            from backend.services import agent_knowledge_vectors as kb_vectors
            kb_vectors.schedule_sync(agent.id)
        except Exception:
            pass
        return {**result, "total": len(products)}
    except sheets_leads.SheetError as e:
        db.rollback()
        return _fail(db, agent, str(e))
    except Exception as e:
        db.rollback()
        logger.warning(f"[CATALOG-SYNC] agent {agent.id}: {e}", exc_info=True)
        return _fail(db, agent, "Не получилось обновить меню — попробуем ещё раз через час")


def _fail(db, agent, message: str) -> Dict[str, Any]:
    try:
        db.refresh(agent)
        s = state(agent)
        s.update({"last_at": _now().isoformat(), "error": message[:400]})
        agent.catalog_sync = s
        db.commit()
    except Exception:
        db.rollback()
    return {"error": message}


def due_agent_ids(db) -> list:
    from sqlalchemy import text
    rows = db.execute(text(
        "SELECT id, catalog_sync->>'last_at' FROM agent_configs "
        "WHERE catalog_sync IS NOT NULL AND (catalog_sync->>'on') = 'true' LIMIT 500")).fetchall()
    border = _now() - timedelta(minutes=SYNC_MINUTES)
    out = []
    for aid, last in rows:
        try:
            when = datetime.fromisoformat(last) if last else None
        except ValueError:
            when = None
        if when is None or when < border:
            out.append(aid)
    return out[:MAX_PER_TICK]


def _sync_by_id(agent_id) -> Dict[str, Any]:
    from backend.db.session import SessionLocal
    from backend.models.agent_config import AgentConfig
    db = SessionLocal()
    try:
        agent = db.query(AgentConfig).filter(AgentConfig.id == agent_id).first()
        if agent is None:
            return {}
        res = sync_one(db, agent)
        if res.get("error"):
            logger.info(f"[CATALOG-SYNC] agent {agent_id}: {res['error']}")
        else:
            logger.info(f"[CATALOG-SYNC] agent {agent_id}: {res}")
        return res
    finally:
        db.close()


async def tick(db) -> int:
    """Из weekly_jobs (раз в 5 мин, главный воркер): обновить меню, у которых подошёл срок."""
    try:
        ids = due_agent_ids(db)
    except Exception as e:
        db.rollback()
        logger.warning(f"[CATALOG-SYNC] список агентов не получен: {e}")
        return 0
    for aid in ids:
        await asyncio.to_thread(_sync_by_id, aid)
    return len(ids)
