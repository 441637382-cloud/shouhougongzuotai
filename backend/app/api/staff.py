"""登录、成员和分组。"""

import uuid

from fastapi import APIRouter, Cookie, Depends, HTTPException, Response, status
from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import auth, duty_roster, routing, sso
from app.config import settings
from app.db import get_session
from app.models import Role, Staff, Team
from app.schemas import (AuthState, LoginIn, PasswordIn, SetupIn, StaffIn, StaffOut, StaffPatch, StatusIn,
                         TeamIn, TeamOut, TeamPatch)

router = APIRouter(prefix="/api")


def staff_out(s: Staff, open_count: int = 0, duty: set[str] = frozenset()) -> StaffOut:
    return StaffOut(id=s.id, name=s.name, username=s.username, email=s.email, role=s.role,
                    team=TeamOut.model_validate(s.team) if s.team else None, active=s.active, status=s.status,
                    online=auth.is_online(s), last_seen=s.last_seen, open_count=open_count,
                    on_duty=s.role == Role.SUPPORT and s.name in duty,
                    has_password=bool(s.password_hash), sso_subject=s.sso_account.subject if s.sso_account else None)


# ---------- 登录 ----------


@router.get("/auth/state", response_model=AuthState)
def auth_state(session: Session = Depends(get_session)) -> AuthState:
    on = settings.sso_enabled
    return AuthState(needs_setup=auth.needs_setup(session), sso_enabled=on,
                     sso_login_url=sso.login_url() if on else None, sso_logout_url=sso.logout_url() if on else None,
                     password_login=settings.password_login)


SSO_ONLY = "工作台只能用网易账号登录"


def _password_login_on() -> None:
    """配了公司单点登录后，账号密码登录、改密码、设密码都关掉（应急开关 PASSWORD_LOGIN_ENABLED 打开时除外）。"""
    if not settings.password_login:
        raise HTTPException(status.HTTP_403_FORBIDDEN, SSO_ONLY)


@router.post("/auth/setup", response_model=StaffOut, status_code=status.HTTP_201_CREATED)
def setup(body: SetupIn, response: Response, session: Session = Depends(get_session)) -> StaffOut:
    """第一次使用：设管理员账号并直接登录。已经有账号后不能再用。"""
    if not auth.needs_setup(session):
        raise HTTPException(status.HTTP_409_CONFLICT, "已经设置过管理员了，请直接登录")
    staff = Staff(name=body.name, username=body.username, password_hash=auth.hash_password(body.password),
                  role=Role.ADMIN)
    session.add(staff)
    session.flush()
    auth.login(session, staff, response)
    session.commit()
    return staff_out(staff)


@router.post("/auth/login", response_model=StaffOut, dependencies=[Depends(_password_login_on)])
def login(body: LoginIn, response: Response, session: Session = Depends(get_session)) -> StaffOut:
    staff = session.scalar(select(Staff).where(Staff.username == body.username.strip()))
    if staff is None or not auth.verify_password(body.password, staff.password_hash):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号或密码不对")
    if not staff.active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "这个账号已停用，请联系管理员")
    auth.login(session, staff, response)
    session.commit()
    return staff_out(staff)


@router.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(response: Response, wb_session: str | None = Cookie(default=None),
           session: Session = Depends(get_session)) -> None:
    auth.logout(session, wb_session, response)
    session.commit()


@router.get("/auth/me", response_model=StaffOut)
def me(staff: Staff = Depends(auth.signed_in)) -> StaffOut:
    return staff_out(staff)


@router.put("/auth/me/status", response_model=StaffOut)
def set_status(body: StatusIn, staff: Staff = Depends(auth.current_staff),
               session: Session = Depends(get_session)) -> StaffOut:
    """切换在线 / 离开。离开时不接新会话。"""
    staff.status = body.status
    session.commit()
    return staff_out(staff)


@router.put("/auth/me/password", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(_password_login_on)])
def change_password(body: PasswordIn, staff: Staff = Depends(auth.signed_in),
                    session: Session = Depends(get_session)) -> None:
    if not auth.verify_password(body.old_password, staff.password_hash):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "原密码不对")
    staff.password_hash = auth.hash_password(body.new_password)
    session.commit()


# ---------- 成员、分组 ----------


@router.get("/teams", response_model=list[TeamOut], dependencies=[Depends(auth.current_staff)])
def list_teams(session: Session = Depends(get_session)) -> list[Team]:
    return list(session.scalars(select(Team).order_by(Team.sort, Team.name)))


@router.post("/teams", response_model=TeamOut, status_code=status.HTTP_201_CREATED)
def add_team(body: TeamIn, _: Staff = Depends(auth.require_admin), session: Session = Depends(get_session)) -> Team:
    if session.scalar(select(Team.id).where(Team.name == body.name)):
        raise HTTPException(status.HTTP_409_CONFLICT, "分组名称已存在")
    team = Team(name=body.name)
    session.add(team)
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "分组名称已存在") from exc
    session.refresh(team)
    return team


@router.patch("/teams/{team_id}", response_model=TeamOut)
def edit_team(team_id: uuid.UUID, body: TeamPatch, _: Staff = Depends(auth.require_admin),
              session: Session = Depends(get_session)) -> Team:
    team = session.get(Team, team_id)
    if team is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "分组不存在")
    if body.lead_id is not None and session.get(Staff, body.lead_id) is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "成员不存在")
    if "ops_for_team_id" in body.model_fields_set:
        target = session.get(Team, body.ops_for_team_id) if body.ops_for_team_id else None
        if body.ops_for_team_id and (target is None or target.id == team.id or target.ops_for_team_id):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "运维搭档目标无效")
        if target:
            if session.scalar(select(Team.id).where(Team.ops_for_team_id == team.id)):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "已有运维搭档的组不能成为运维搭档")
            other = session.scalar(select(Team).where(Team.ops_for_team_id == target.id, Team.id != team.id))
            if other:
                raise HTTPException(status.HTTP_409_CONFLICT, f"{other.name} 已经是它的运维搭档")
        team.ops_for_team_id = body.ops_for_team_id
    if "lead_id" in body.model_fields_set:
        team.lead_id = body.lead_id
    if "popo_owner_id" in body.model_fields_set:
        from app import knowledge_owners
        owner = session.get(Staff, body.popo_owner_id) if body.popo_owner_id else None
        if body.popo_owner_id and (owner is None or not owner.can_own or owner.team_id != team.id):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "泡泡负责人要选本组在用的成员")
        if body.popo_owner_id and knowledge_owners.line_of_team(team) is None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "只有 BI、数据中台这类技术支持组能设泡泡负责人")
        team.popo_owner_id = body.popo_owner_id
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        other = session.scalar(select(Team).where(Team.ops_for_team_id == body.ops_for_team_id, Team.id != team_id))
        raise HTTPException(status.HTTP_409_CONFLICT, f"{other.name if other else '其他组'} 已经是它的运维搭档") from exc
    session.refresh(team)
    return team


@router.get("/staff", response_model=list[StaffOut], dependencies=[Depends(auth.current_staff)])
def list_staff(session: Session = Depends(get_session)) -> list[StaffOut]:
    """全部成员（转给同事时要看谁在线、手上有几个会话）。"""
    # 管理员、技术支持在前，开发排后面
    role_order = case((Staff.role == Role.ADMIN, 0), (Staff.role == Role.SUPPORT, 1), else_=2)
    rows = session.scalars(select(Staff).order_by(Staff.active.desc(), role_order, Staff.created_at))
    counts = routing.open_counts(session)
    duty = duty_roster.duty_names()
    return [staff_out(s, counts.get(s.id, 0), duty) for s in rows]


def _team(session: Session, team_id: uuid.UUID | None) -> Team | None:
    if team_id is None:
        return None
    team = session.get(Team, team_id)
    if team is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "分组不存在")
    return team


def _commit_unique(session: Session) -> None:
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "姓名或账号已经有人用了") from exc


def _check_password(password: str | None, *, required: bool) -> None:
    if password and not settings.password_login:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"{SSO_ONLY}，不用设密码")
    if required and not password and not settings.sso_enabled:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "要设初始密码，不然登录不了")


@router.post("/staff", response_model=StaffOut, status_code=status.HTTP_201_CREATED)
def add_staff(body: StaffIn, _: Staff = Depends(auth.require_admin),
              session: Session = Depends(get_session)) -> StaffOut:
    """加成员。只用网易账号登录时不设密码，对方第一次用网易账号登录时按账号或姓名自动绑上（或由管理员先绑好公司账号）。"""
    _check_password(body.password, required=True)
    staff = Staff(name=body.name, username=body.username,
                  password_hash=auth.hash_password(body.password) if body.password else "",
                  role=body.role, email=body.email, team_id=_team(session, body.team_id).id if body.team_id else None)
    session.add(staff)
    _commit_unique(session)
    session.refresh(staff)
    return staff_out(staff)


def _other_active_admins(session: Session, staff: Staff) -> int:
    return session.scalar(select(func.count(Staff.id)).where(
        Staff.role == Role.ADMIN, Staff.active.is_(True), Staff.id != staff.id))


@router.patch("/staff/{staff_id}", response_model=StaffOut)
def edit_staff(staff_id: uuid.UUID, body: StaffPatch, _: Staff = Depends(auth.require_admin),
               session: Session = Depends(get_session)) -> StaffOut:
    staff = session.get(Staff, staff_id)
    if staff is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "成员不存在")
    _check_password(body.password, required=False)
    losing_admin = staff.role == Role.ADMIN and (body.role not in (None, Role.ADMIN) or body.active is False)
    # 改成管理员（只分配不接）、开发（只看运营看板）的人不再接会话和工单
    stops_taking = staff.role == Role.SUPPORT and body.role in (Role.ADMIN, Role.DEVELOPER)
    if losing_admin and not _other_active_admins(session, staff):
        raise HTTPException(status.HTTP_409_CONFLICT, "至少要留一个能用的管理员")
    if "email" in body.model_fields_set:
        staff.email = body.email
    if body.name is not None:
        staff.name = body.name
    if body.role is not None:
        staff.role = body.role
    if body.clear_team:
        staff.team_id = None
    elif body.team_id is not None:
        staff.team_id = _team(session, body.team_id).id
    if body.active is not None:
        staff.active = body.active
    if body.password is not None:
        staff.password_hash = auth.hash_password(body.password)
    if body.active is False or stops_taking:
        # 停用的人、改成管理员或开发的人手上的会话、工单按规则交给别人
        session.flush()
        routing.release(session, staff)
    _commit_unique(session)
    session.refresh(staff)
    return staff_out(staff)
