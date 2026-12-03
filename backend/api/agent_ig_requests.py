"""
Instagram: авто-принятие «Запросов на переписку» — кабинет владельца (Старт, Profi, Beauty).

  GET    /api/agent/instagram-requests            — состояние: вход, папки, сколько принято, ошибка
  POST   /api/agent/instagram-requests/login      — {username, password}: вход в Instagram (поток входа)
  POST   /api/agent/instagram-requests/code       — {code}: код подтверждения (2FA / «Это вы?»)
  POST   /api/agent/instagram-requests/approved   — «Я подтвердил»: выбрал число в приложении Instagram
  PATCH  /api/agent/instagram-requests/settings   — {accept_requests, accept_hidden}
  POST   /api/agent/instagram-requests/check      — проверить «Запросы» сейчас
  DELETE /api/agent/instagram-requests            — отключить и стереть сохранённый вход

Логика — services/ig_requests_service.py. Пароль не сохраняется. Сотрудникам закрыто
(нет правила в team_service.STAFF_RULES) — только владелец.
"""

import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from backend.core.dependencies import get_current_user
from backend.core.logging import get_logger
from backend.db.session import get_db
from backend.models.agent_config import AgentConfig
from backend.models.ig_requests import IgRequestsStatus as St
from backend.models.user import User
from backend.services import ig_requests_service as svc

logger = get_logger(__name__)
router = APIRouter()


class LoginRequest(BaseModel):
    username: str
    password: str


class CodeRequest(BaseModel):
    code: str


class SettingsRequest(BaseModel):
    accept_requests: Optional[bool] = None
    accept_hidden: Optional[bool] = None


def _agent(db: Session, user: User, agent_id: Optional[str]) -> AgentConfig:
    q = db.query(AgentConfig).filter(AgentConfig.user_id == user.id)
    agent = None
    if agent_id:
        try:
            agent = q.filter(AgentConfig.id == agent_id).first()
        except Exception:
            db.rollback()
            agent = None
    else:
        agent = q.order_by(AgentConfig.created_at.asc()).first()
    if agent is None:
        raise HTTPException(status_code=404, detail="Сначала создайте бота")
    return agent


def _guard(user: User) -> None:
    if not svc.available():
        raise HTTPException(status_code=503, detail=svc.unavailable_reason())
    try:
        ok = user.has_agent_chat_access()
    except Exception:
        ok = False
    if not ok:
        raise HTTPException(status_code=402, detail="Бот в Instagram работает на тарифе с ботом. Оформите тариф")


@router.get("")
def get_state(agent_id: Optional[str] = Query(None), current_user: User = Depends(get_current_user),
              db: Session = Depends(get_db)):
    agent = _agent(db, current_user, agent_id)
    return svc.state(db, agent)


@router.post("/login")
def login(body: LoginRequest, agent_id: Optional[str] = Query(None),
          current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _guard(current_user)
    agent = _agent(db, current_user, agent_id)
    username = svc.clean_username(body.username)
    if not username:
        raise HTTPException(status_code=400, detail="Укажите имя аккаунта Instagram (как в профиле, без @)")
    password = body.password or ""
    if not password.strip() or len(password) > 200:
        raise HTTPException(status_code=400, detail="Введите пароль Instagram")
    acc = svc.get_account(db, agent.id)
    if acc is not None and acc.status in (St.LOGGING_IN, St.NEED_CODE) and not svc.expire_stale_login(db, acc):
        # новая попытка поверх незаконченной: старый поток увидит смену attempt и выйдет
        logger.info(f"[IG-REQ] new login over unfinished attempt for agent {agent.id}")
    svc.start_login(db, agent, username, password)
    logger.info(f"[IG-REQ] login started for agent {agent.id} (@{username})")
    return svc.state(db, agent)


@router.post("/code")
def code(body: CodeRequest, agent_id: Optional[str] = Query(None),
         current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    agent = _agent(db, current_user, agent_id)
    value = re.sub(r"\D", "", body.code or "")
    if not 4 <= len(value) <= 8:
        raise HTTPException(status_code=400, detail="Введите код из цифр — обычно их 6")
    acc = svc.get_account(db, agent.id)
    if not svc.submit_code(db, acc, value):
        raise HTTPException(status_code=409, detail="Код сейчас не ждём. Нажмите «Включить» и начните вход заново")
    return svc.state(db, agent)


@router.post("/approved")
def approved(agent_id: Optional[str] = Query(None), current_user: User = Depends(get_current_user),
             db: Session = Depends(get_db)):
    agent = _agent(db, current_user, agent_id)
    acc = svc.get_account(db, agent.id)
    if not svc.confirm_approval(db, acc):
        raise HTTPException(status_code=409, detail="Подтверждение сейчас не ждём. Нажмите «Включить» и начните вход заново")
    return svc.state(db, agent)


@router.patch("/settings")
def save_settings(body: SettingsRequest, agent_id: Optional[str] = Query(None),
                  current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    agent = _agent(db, current_user, agent_id)
    acc = svc.get_or_create(db, agent)
    if body.accept_requests is not None:
        acc.accept_requests = bool(body.accept_requests)
    if body.accept_hidden is not None:
        acc.accept_hidden = bool(body.accept_hidden)
    db.commit()
    return svc.state(db, agent)


@router.post("/check")
def check_now(agent_id: Optional[str] = Query(None), current_user: User = Depends(get_current_user),
              db: Session = Depends(get_db)):
    agent = _agent(db, current_user, agent_id)
    acc = svc.get_account(db, agent.id)
    if acc is None or acc.status != St.ACTIVE:
        raise HTTPException(status_code=409, detail="Сначала войдите в Instagram")
    acc.next_check_at = svc._now()
    db.commit()
    return svc.state(db, agent)


@router.delete("")
def disconnect(agent_id: Optional[str] = Query(None), current_user: User = Depends(get_current_user),
               db: Session = Depends(get_db)):
    agent = _agent(db, current_user, agent_id)
    svc.disconnect(db, svc.get_account(db, agent.id))
    return svc.state(db, agent)
