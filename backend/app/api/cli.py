"""命令行工具 wb 的后台：给内部同事和他们本地的 AI 用，只能查。

- /api/cli/tokens：本人在网页上生成、停用自己的令牌（要登录网页，令牌自己不能管令牌）
- /api/cli/queries：查询记录，本人看自己的，管理员看全部
- /api/cli/wb：下载客户端（里面没有任何密钥）
- /api/cli/v1/*：查询接口，认令牌；令牌在工作台别的接口上一律不管用
"""

import secrets
import uuid
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Cookie, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.auth import DEV_ONLY, _aware, _now, _token_hash, current_staff, signed_in
from app.cli import lookup
from app.config import settings
from app.db import get_session
from app.models import CliQuery, CliToken, Role, Staff

router = APIRouter(prefix="/api/cli")

PREFIX = "wbcli_"
TOKEN_DAYS = 90
MAX_TOKENS = 5
PER_MINUTE = 60
CLIENT = Path(__file__).resolve().parent.parent / "cli" / "wb.py"


class TokenIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("给令牌起个名字")
        return v.strip()


def _iso(value):
    return _aware(value).isoformat() if value else None


def _out(t: CliToken) -> dict:
    return {"id": str(t.id), "name": t.name, "hint": t.hint, "created_at": _iso(t.created_at),
            "expires_at": _iso(t.expires_at), "last_used_at": _iso(t.last_used_at), "expired": _aware(t.expires_at) < _now()}


def _mine(session: Session, staff: Staff) -> list[CliToken]:
    return list(session.scalars(select(CliToken).where(CliToken.staff_id == staff.id, CliToken.revoked_at.is_(None))
                                .order_by(CliToken.created_at.desc())))


@router.get("/tokens")
def tokens(staff: Staff = Depends(current_staff), session: Session = Depends(get_session)) -> list[dict]:
    return [_out(t) for t in _mine(session, staff)]


@router.post("/tokens", status_code=201)
def create_token(body: TokenIn, response: Response, staff: Staff = Depends(current_staff),
                 session: Session = Depends(get_session)) -> dict:
    """生成令牌。原文只在这次返回里有，之后谁也看不到。"""
    if sum(_aware(t.expires_at) >= _now() for t in _mine(session, staff)) >= MAX_TOKENS:
        raise HTTPException(409, f"每人最多 {MAX_TOKENS} 个在用的令牌，先停用不用的")
    raw = PREFIX + secrets.token_urlsafe(32)
    row = CliToken(staff_id=staff.id, token_hash=_token_hash(raw), name=body.name, hint=raw[-4:],
                   expires_at=_now() + timedelta(days=TOKEN_DAYS))
    session.add(row)
    session.commit()
    response.headers["Cache-Control"] = "no-store"
    return {**_out(row), "token": raw}


@router.delete("/tokens/{token_id}", status_code=204)
def revoke_token(token_id: uuid.UUID, staff: Staff = Depends(current_staff), session: Session = Depends(get_session)) -> None:
    row = session.get(CliToken, token_id)
    if row is None or row.staff_id != staff.id:
        raise HTTPException(404, "没有这个令牌")
    if row.revoked_at is None:
        row.revoked_at = _now()
        session.commit()


@router.get("/queries")
def queries(limit: int = Query(20, ge=1, le=200), staff: Staff = Depends(current_staff),
            session: Session = Depends(get_session)) -> list[dict]:
    """查询记录，新的在前。"""
    stmt = select(CliQuery).order_by(CliQuery.at.desc()).limit(limit)
    if staff.role != Role.ADMIN:
        stmt = stmt.where(CliQuery.staff_id == staff.id)
    return [{"staff_name": q.staff_name, "token_name": q.token_name, "query": q.query, "outcome": q.outcome,
             "at": _iso(q.at)} for q in session.scalars(stmt)]


@router.get("/wb")
def client(request: Request) -> Response:
    """客户端脚本，把这个工作台的地址填进去。"""
    site = settings.site_url or str(request.base_url).rstrip("/")
    return Response(CLIENT.read_text(encoding="utf-8").replace("__SITE__", site), media_type="text/x-python; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="wb.py"', "Cache-Control": "no-cache"})


# ---------- 查询接口（认令牌） ----------


class Caller:
    def __init__(self, staff: Staff, token: CliToken | None):
        self.staff, self.token = staff, token


def caller(authorization: str | None = Header(default=None), wb_session: str | None = Cookie(default=None),
           session: Session = Depends(get_session)) -> Caller:
    """带了令牌就只看令牌；没带的认网页登录（在浏览器里试查）。人停用、改成开发，令牌马上跟着失效。"""
    if authorization is None:
        return Caller(current_staff(signed_in(wb_session, session)), None)
    scheme, _, raw = authorization.partition(" ")
    row = session.scalar(select(CliToken).where(CliToken.token_hash == _token_hash(raw.strip()))) if scheme.lower() == "bearer" else None
    staff = session.get(Staff, row.staff_id) if row else None
    if row is None or row.revoked_at or staff is None or not staff.active:
        raise HTTPException(401, "令牌不对或已停用，请到工作台右上角「命令行工具」重新生成")
    if _aware(row.expires_at) < _now():
        raise HTTPException(401, "令牌过期了，请到工作台右上角「命令行工具」重新生成")
    if staff.role == Role.DEVELOPER:
        raise HTTPException(403, DEV_ONLY)
    # 不更新 staff.last_seen：命令行在用不等于人在工作台前，不能因此被分会话
    if row.last_used_at is None or _now() - _aware(row.last_used_at) > timedelta(minutes=1):
        row.last_used_at = _now()
    session.commit()
    return Caller(staff, row)


@router.get("/v1/me")
def me(who: Caller = Depends(caller)) -> dict:
    return {"name": who.staff.name, "token": who.token.name if who.token else None,
            "expires_at": _iso(who.token.expires_at) if who.token else None}


@router.get("/v1/customer")
def customer(name: str = Query(min_length=1, max_length=100), changes: int = Query(5, ge=0, le=20),
             who: Caller = Depends(caller), session: Session = Depends(get_session)) -> dict:
    """一家客户的部署版本、最近版本变更、负责人。"""
    name = name.strip()
    if not name:
        raise HTTPException(422, "请写客户名")
    recent = session.scalar(select(func.count()).select_from(CliQuery).where(
        CliQuery.staff_id == who.staff.id, CliQuery.at > _now() - timedelta(minutes=1)))
    if recent >= PER_MINUTE:
        raise HTTPException(429, f"查得太快了，每分钟最多 {PER_MINUTE} 次，请稍后再试")
    # 先记下来再查：旧系统出错的那次也留记录
    log = CliQuery(staff_id=who.staff.id, staff_name=who.staff.name, token_name=who.token.name if who.token else None, query=name)
    session.add(log)
    session.commit()
    result = lookup.customer(session, who.staff, name, changes)
    log.outcome = "found" if result["found"] else "candidates" if result["candidates"] else "none"
    session.commit()
    return result
