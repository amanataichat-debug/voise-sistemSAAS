"""
Сотрудники кабинета (ветка 1811-niche-admin-speed) — /api/team.

Владелец:
  GET    /api/team                          — сотрудники, цена места, сколько в месяц, разделы для галочек
  POST   /api/team                          — добавить (оплата места сразу) → пароль показывается один раз
  PATCH  /api/team/{id}                     — имя, телефон, должность, email, разделы
  POST   /api/team/{id}/password            — новый пароль (свой или сгенерировать), старые входы сбрасываются;
                                              {send_email: true} — сразу письмо сотруднику с входом
  POST   /api/team/{id}/send-access         — письмо сотруднику: email + пароль (пароль сверяется с текущим)
  master_id в POST/PATCH — мастер журнала, к которому привязан вход (один вход — один мастер; "" — отвязать)
  role_id в POST/PATCH — своя роль: разделы и должность из неё ("" — без роли)
  POST   /api/team/roles, PATCH/DELETE /api/team/roles/{id} — свои роли владельца {title, permissions}
Управляющий (сотрудник с разделом «Сотрудники»): GET /api/team — только мастера; deactivate / activate /
password / send-access — только мастерам («Свой журнал»), не себе; добавлять, править и удалять — нет.
  POST   /api/team/{id}/deactivate          — выключить (место не возвращается, срок оплаты сохраняется)
  POST   /api/team/{id}/activate            — включить (срок прошёл — оплатить новый месяц)
  DELETE /api/team/{id}                     — удалить
Сотрудник:
  GET    /api/team/me                       — кто я, мои разделы
  POST   /api/team/me/password              — сменить свой пароль

Оплата и продление мест, проверка прав сотрудника на каждом запросе — services/team_service.py.
"""

from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.core.dependencies import (ensure_not_impersonating, ensure_owner, get_current_user,
                                       is_staff)
from backend.core.logging import get_logger
from backend.db.session import get_db
from backend.models.user import User
from backend.services import team_service as ts

logger = get_logger(__name__)
router = APIRouter(prefix="/api/team", tags=["Team"])


class MemberCreate(BaseModel):
    name: str = Field(..., max_length=120)
    email: str = Field(..., max_length=255)
    password: Optional[str] = Field(None, max_length=128)
    phone: Optional[str] = Field(None, max_length=40)
    role_title: Optional[str] = Field(None, max_length=80)
    permissions: List[str] = Field(default_factory=list)
    master_id: Optional[str] = Field(None, max_length=64)
    role_id: Optional[str] = Field(None, max_length=64)
    send_email: bool = False


class MemberUpdate(BaseModel):
    name: Optional[str] = Field(None, max_length=120)
    email: Optional[str] = Field(None, max_length=255)
    phone: Optional[str] = Field(None, max_length=40)
    role_title: Optional[str] = Field(None, max_length=80)
    permissions: Optional[List[str]] = None
    master_id: Optional[str] = Field(None, max_length=64)
    role_id: Optional[str] = Field(None, max_length=64)


class RoleIn(BaseModel):
    title: str = Field(..., max_length=80)
    permissions: List[str] = Field(default_factory=list)


class PasswordSet(BaseModel):
    password: Optional[str] = Field(None, max_length=128)
    send_email: bool = False


class AccessSend(BaseModel):
    password: str = Field(..., max_length=128)


class OwnPassword(BaseModel):
    current_password: str = Field(..., max_length=128)
    new_password: str = Field(..., max_length=128)


def _fail(e: ts.TeamError):
    raise HTTPException(status_code=e.status, detail={"error": e.code, "message": e.message, **e.extra})


def _owner(user: User) -> User:
    ensure_owner(user, "Управление сотрудниками")
    return user


def _viewer(user: User) -> Optional[str]:
    """Кто смотрит: None — владелец; id сотрудника — управляющий с разделом «Сотрудники» (иначе 403)."""
    if not is_staff(user):
        return None
    perms = set(((getattr(user, "_staff", None) or {}).get("permissions")) or [])
    if ts.TEAM_PERM not in perms:
        ensure_owner(user, "Управление сотрудниками")
    return str(user._staff_member_id)


def _manage(db: Session, user: User, member_id: str) -> Optional[str]:
    """Владелец — любого; управляющий — только мастера («Свой журнал») и не себя."""
    viewer = _viewer(user)
    if viewer:
        try:
            m = ts._get_member(db, user.id, member_id)
        except ts.TeamError as e:
            _fail(e)
        if str(m.id) == viewer or not ts.is_master_only(m.permissions):
            raise HTTPException(status_code=403, detail={"error": "staff_forbidden",
                                                         "message": "Управляющий включает, выключает и меняет пароль только мастерам"})
    return viewer


def _money_guard(db: Session, user: User) -> None:
    """Вход поддержки в кабинет клиента не тратит деньги клиента. Voksy Beauty (места в тарифе) и
    бесплатные кабинеты — можно: поддержка помогает салону завести мастеров и администраторов."""
    if ts.seats_cost_money(db, user):
        ensure_not_impersonating(user, "Оплата места сотрудника")


def _mail(db: Session, user: User, member_id, password: Optional[str]) -> Dict[str, Any]:
    """Письмо сотруднику с входом. Не ушло — не ошибка запроса: пароль уже сменён, владелец передаст сам."""
    if not password:
        return {"sent": False, "message": "Нет пароля для письма"}
    try:
        ts.send_access_email(db, user, member_id, password)
        return {"sent": True}
    except ts.TeamError as e:
        return {"sent": False, "message": e.message}


# ───────────────────────────── сотрудник ─────────────────────────────

@router.get("/me")
def team_me(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if not is_staff(current_user):
        return {"staff": None}
    return {"staff": ts.staff_profile(db, current_user, current_user._staff_member_id)}


@router.post("/me/password")
def team_me_password(body: OwnPassword, current_user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    if not is_staff(current_user):
        raise HTTPException(status_code=400, detail={"error": "not_staff", "message": "Свой пароль владелец меняет в Настройках"})
    try:
        m = ts.change_own_password(db, current_user._staff_member_id, body.current_password, body.new_password)
    except ts.TeamError as e:
        _fail(e)
    # Новый токен: старые входы сотрудника (другие телефоны) после смены пароля не действуют
    from backend.core.security import create_staff_token
    return {"success": True, "token": create_staff_token(current_user.id, m.id, m.token_version)}


# ───────────────────────────── владелец ─────────────────────────────

@router.get("")
def team_list(current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    viewer = _viewer(current_user)
    return ts.team_summary(db, current_user, viewer=viewer)


# ── свои роли владельца ──

@router.post("/roles")
def team_role_create(body: RoleIn, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _owner(current_user)
    try:
        r = ts.save_role(db, current_user, title=body.title, permissions=body.permissions)
    except ts.TeamError as e:
        _fail(e)
    return {"success": True, "role": ts.role_dict(r), "team": ts.team_summary(db, current_user)}


@router.patch("/roles/{role_id}")
def team_role_update(role_id: str, body: RoleIn, current_user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    _owner(current_user)
    try:
        r = ts.save_role(db, current_user, title=body.title, permissions=body.permissions, role_id=role_id)
    except ts.TeamError as e:
        _fail(e)
    return {"success": True, "role": ts.role_dict(r), "team": ts.team_summary(db, current_user)}


@router.delete("/roles/{role_id}")
def team_role_delete(role_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _owner(current_user)
    try:
        ts.delete_role(db, current_user, role_id)
    except ts.TeamError as e:
        _fail(e)
    return {"success": True, "team": ts.team_summary(db, current_user)}


@router.post("")
def team_create(body: MemberCreate, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _owner(current_user)
    _money_guard(db, current_user)
    try:
        m, pw = ts.create_member(db, current_user, name=body.name, email=body.email, password=body.password,
                                 phone=body.phone, role_title=body.role_title, permissions=body.permissions,
                                 master_id=body.master_id or None, role_id=body.role_id or None)
    except ts.TeamError as e:
        _fail(e)
    mail = _mail(db, current_user, m.id, pw) if body.send_email else None
    db.refresh(current_user)
    team = ts.team_summary(db, current_user)
    member = next((x for x in team["members"] if x["id"] == str(m.id)), ts.member_dict(m))
    return {"success": True, "member": member, "password": pw, "team": team, "email": mail}


@router.patch("/{member_id}")
def team_update(member_id: str, body: MemberUpdate, current_user: User = Depends(get_current_user),
                db: Session = Depends(get_db)):
    _owner(current_user)
    extra = {"master_id": body.master_id or None} if "master_id" in body.model_fields_set else {}
    if "role_id" in body.model_fields_set:
        extra["role_id"] = body.role_id or None
    try:
        m = ts.update_member(db, current_user, member_id, name=body.name, phone=body.phone,
                             role_title=body.role_title, permissions=body.permissions, email=body.email, **extra)
    except ts.TeamError as e:
        _fail(e)
    team = ts.team_summary(db, current_user)
    member = next((x for x in team["members"] if x["id"] == str(m.id)), ts.member_dict(m))
    return {"success": True, "member": member, "team": team}


@router.post("/{member_id}/password")
def team_password(member_id: str, body: PasswordSet, current_user: User = Depends(get_current_user),
                  db: Session = Depends(get_db)):
    _manage(db, current_user, member_id)
    try:
        m, pw = ts.set_password(db, current_user, member_id, body.password)
    except ts.TeamError as e:
        _fail(e)
    mail = _mail(db, current_user, m.id, pw) if body.send_email else None
    return {"success": True, "member": ts.member_dict(m), "password": pw, "email": mail}


@router.post("/{member_id}/send-access")
def team_send_access(member_id: str, body: AccessSend, current_user: User = Depends(get_current_user),
                     db: Session = Depends(get_db)):
    """Письмо сотруднику с входом. Пароль — тот, что только что показали владельцу (сверяется с хэшем)."""
    _manage(db, current_user, member_id)
    try:
        m = ts.send_access_email(db, current_user, member_id, body.password)
    except ts.TeamError as e:
        _fail(e)
    return {"success": True, "email": m.email}


@router.post("/{member_id}/deactivate")
def team_deactivate(member_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    viewer = _manage(db, current_user, member_id)
    try:
        m = ts.deactivate(db, current_user, member_id, "owner")
    except ts.TeamError as e:
        _fail(e)
    return {"success": True, "member": ts.member_dict(m), "team": ts.team_summary(db, current_user, viewer=viewer)}


@router.post("/{member_id}/activate")
def team_activate(member_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    viewer = _manage(db, current_user, member_id)
    if viewer and ts.seats_cost_money(db, current_user):
        raise HTTPException(status_code=403, detail={"error": "staff_forbidden",
                                                     "message": "Включение платного места — только владелец кабинета"})
    _money_guard(db, current_user)
    try:
        m = ts.activate(db, current_user, member_id)
    except ts.TeamError as e:
        _fail(e)
    db.refresh(current_user)
    return {"success": True, "member": ts.member_dict(m), "team": ts.team_summary(db, current_user, viewer=viewer)}


@router.delete("/{member_id}")
def team_delete(member_id: str, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    _owner(current_user)
    try:
        ts.delete_member(db, current_user, member_id)
    except ts.TeamError as e:
        _fail(e)
    return {"success": True, "team": ts.team_summary(db, current_user)}
