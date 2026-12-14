"""维保到期跟进接口（只给管理员）：客户清单、改分类和下次跟进、写跟进记录。"""

from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth import require_ops_viewer
from app.db import get_session
from app.models import Staff
from app.renewals.models import STAGES, RenewalItem, RenewalNote

router = APIRouter(prefix="/api/ops/renewals", dependencies=[Depends(require_ops_viewer)])
CN = timezone(timedelta(hours=8))


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ItemIn(BaseModel):
    customer: str = Field(min_length=1, max_length=128)
    product: str = Field(default="BI", max_length=16)
    expire_on: date | None = None
    expire_basis: str = Field(default="", max_length=200)
    fpm: str = Field(default="", max_length=200)
    sales: str = Field(default="", max_length=64)
    support: str = Field(default="", max_length=64)
    stage: str = "待定"
    situation: str = Field(default="", max_length=2000)
    next_step: str = Field(default="", max_length=200)
    next_on: date | None = None

    @field_validator("customer", "product", "expire_basis", "fpm", "sales", "support", "situation", "next_step")
    @classmethod
    def _strip(cls, v: str) -> str:
        return v.strip()

    @field_validator("customer")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        if not v:
            raise ValueError("客户不能为空")
        return v

    @field_validator("stage")
    @classmethod
    def _stage(cls, v: str) -> str:
        if v not in STAGES:
            raise ValueError("分类不对")
        return v


class ItemUpdate(ItemIn):
    version: int


class NoteIn(BaseModel):
    body: str = Field(min_length=1, max_length=2000)

    @field_validator("body")
    @classmethod
    def _body(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("跟进内容不能为空")
        return v


def _aware(t: datetime | None) -> datetime | None:
    # SQLite 读回的时间不带时区，统一按 UTC 给出，网页才能换成本地时间
    return t.replace(tzinfo=timezone.utc) if t and t.tzinfo is None else t


def _note_out(n: RenewalNote) -> dict:
    return {"id": str(n.id), "kind": n.kind, "author": n.author, "body": n.body, "at": _aware(n.at)}


def _item_out(it: RenewalItem, last: RenewalNote | None, count: int) -> dict:
    return {
        "id": it.id, "customer": it.customer, "product": it.product, "expire_on": it.expire_on,
        "expire_basis": it.expire_basis, "fpm": it.fpm, "sales": it.sales, "support": it.support,
        "stage": it.stage, "situation": it.situation, "next_step": it.next_step, "next_on": it.next_on,
        "version": it.version, "updated_by": it.updated_by, "updated_at": _aware(it.updated_at),
        "last_note": _note_out(last) if last else None, "note_count": count,
    }


def _one(session: Session, it: RenewalItem) -> dict:
    last = session.scalar(select(RenewalNote).where(RenewalNote.item_id == it.id, RenewalNote.kind == "note")
                          .order_by(RenewalNote.at.desc()).limit(1))
    count = session.scalar(select(func.count()).select_from(RenewalNote).where(RenewalNote.item_id == it.id)) or 0
    return _item_out(it, last, count)


def _get(session: Session, item_id: int, lock: bool = False) -> RenewalItem:
    # 改、删、写跟进时锁住这一行：核对版本和写入之间不让别人插进来
    it = session.get(RenewalItem, item_id, with_for_update=True if lock else None)
    if it is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "这个客户已经不在跟进清单里了，请刷新")
    return it


def _fmt(v) -> str:
    return v.isoformat() if isinstance(v, date) else (v or "空")


# 这几项改了自动记进跟进记录，回头能看到什么时候改的、谁改的
TRACKED = [("stage", "分类"), ("expire_on", "维保到期"), ("next_on", "下次跟进"), ("next_step", "下一步")]


@router.get("")
def list_items(session: Session = Depends(get_session)) -> dict:
    items = list(session.scalars(select(RenewalItem)))
    notes: dict[int, list[RenewalNote]] = {}
    for n in session.scalars(select(RenewalNote).order_by(RenewalNote.at.desc())):
        notes.setdefault(n.item_id, []).append(n)
    out = []
    for it in items:
        ns = notes.get(it.id, [])
        last = next((n for n in ns if n.kind == "note"), None)
        out.append(_item_out(it, last, len(ns)))
    rank = {s: i for i, s in enumerate(STAGES)}
    out.sort(key=lambda x: (rank.get(x["stage"], 99), x["expire_on"] or date.max, x["customer"]))
    return {"items": out, "stages": STAGES, "today": datetime.now(CN).date()}


@router.post("", status_code=status.HTTP_201_CREATED)
def create_item(body: ItemIn, staff: Staff = Depends(require_ops_viewer), session: Session = Depends(get_session)) -> dict:
    it = RenewalItem(**body.model_dump(), created_by=staff.name, updated_by=staff.name)
    session.add(it)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"「{body.customer}」{body.product} 已经在清单里了") from None
    session.add(RenewalNote(item_id=it.id, kind="change", author=staff.name, body=f"加入跟进清单，分类：{it.stage}"))
    session.commit()
    return _one(session, it)


@router.put("/{item_id}")
def update_item(item_id: int, body: ItemUpdate, staff: Staff = Depends(require_ops_viewer),
                session: Session = Depends(get_session)) -> dict:
    it = _get(session, item_id, lock=True)
    if it.version != body.version:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{it.updated_by or '别人'}刚改过这个客户，请刷新后再改")
    data = body.model_dump(exclude={"version"})
    changes = [f"{label}：{_fmt(getattr(it, key))} → {_fmt(data[key])}"
               for key, label in TRACKED if getattr(it, key) != data[key]]
    for k, v in data.items():
        setattr(it, k, v)
    it.version += 1
    it.updated_by, it.updated_at = staff.name, _now()
    if changes:
        session.add(RenewalNote(item_id=it.id, kind="change", author=staff.name, body="；".join(changes)))
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, f"「{body.customer}」{body.product} 已经在清单里了") from None
    return _one(session, it)


@router.delete("/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_item(item_id: int, version: int = Query(...), session: Session = Depends(get_session)) -> None:
    it = _get(session, item_id, lock=True)
    if it.version != version:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{it.updated_by or '别人'}刚改过这个客户，请刷新后再删")
    # 先删跟进记录再删客户，各删一次（不和数据库的级联删除重复删）
    session.execute(delete(RenewalNote).where(RenewalNote.item_id == it.id))
    session.execute(delete(RenewalItem).where(RenewalItem.id == it.id))
    session.commit()


@router.get("/{item_id}/notes")
def list_notes(item_id: int, session: Session = Depends(get_session)) -> list[dict]:
    _get(session, item_id)
    return [_note_out(n) for n in session.scalars(
        select(RenewalNote).where(RenewalNote.item_id == item_id).order_by(RenewalNote.at.desc()))]


@router.post("/{item_id}/notes", status_code=status.HTTP_201_CREATED)
def add_note(item_id: int, body: NoteIn, staff: Staff = Depends(require_ops_viewer),
             session: Session = Depends(get_session)) -> dict:
    it = _get(session, item_id, lock=True)
    n = RenewalNote(item_id=it.id, kind="note", author=staff.name, body=body.body)
    session.add(n)
    # 加了跟进也算改过：别人拿着旧页面删客户、保存，会提示刷新，不会连这条一起删掉或盖掉
    it.version += 1
    it.updated_by, it.updated_at = staff.name, _now()
    session.commit()
    return _note_out(n) | {"version": it.version}
