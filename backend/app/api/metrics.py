"""运营指标、按客户预览和下载问题处理清单。"""
import time
import uuid
from datetime import date
from threading import Lock
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import require_ops_viewer
from app.config import settings
from app.db import get_session
from app.metrics import dashboard, issues, labeling
from app.metrics.common import Period
from app.metrics.export import workbook
from app.models import Channel

router = APIRouter(prefix="/api/ops/metrics", dependencies=[Depends(require_ops_viewer)])
_cache = {}
_lock = Lock()


def _customer(value):
    if not value.strip():
        raise HTTPException(422, "请填写客户简称")
    return value.strip()


class Selection(BaseModel):
    customer: str
    start: date
    end: date


class Export(Selection):
    records: bool = True
    handler: bool = True
    exclude: set[str] = Field(default_factory=set)


@router.get("")
def metrics(start: date, end: date, team: str = "", channel: str = "", overdue_minutes: int = Query(30, ge=0),
            session: Session = Depends(get_session)):
    period = Period(start, end)
    try:
        team_id = uuid.UUID(team) if team else None
        ch = Channel(channel) if channel else None
    except ValueError as exc:
        raise HTTPException(422, "请检查组和渠道") from exc
    key = (session.get_bind(), period, team_id, ch, overdue_minutes, settings.metrics_exclude_groups,
           settings.ticket_holidays, settings.ticket_workdays)
    with _lock:
        now = time.monotonic()
        for k in list(_cache):
            if _cache[k][0] <= now:
                del _cache[k]
        if key in _cache:
            return _cache[key][1]
    data = dashboard.build(session, period, team_id, ch, overdue_minutes)
    with _lock:
        if len(_cache) >= 128:
            del _cache[next(iter(_cache))]
        _cache[key] = time.monotonic() + 120, data
    return data


@router.get("/customers")
def customers(start: date, end: date, q: str = "", session: Session = Depends(get_session)):
    return issues.customer_list(session, Period(start, end), q)


@router.get("/issues")
def preview(customer: str, start: date, end: date, records: bool = True, session: Session = Depends(get_session)):
    return issues.preview(session, Period(start, end), _customer(customer), records)


@router.post("/issues/label")
def label(body: Selection, session: Session = Depends(get_session)):
    ids = issues.pending_ids(session, Period(body.start, body.end), _customer(body.customer))
    labeling.enqueue(ids)
    return {"queued": len(ids)}  # 这家客户在排队的会话数，重复点也一样


@router.post("/issues/export")
def export(body: Export, session: Session = Depends(get_session)):
    customer = _customer(body.customer)
    data = issues.preview(session, Period(body.start, body.end), customer, body.records)
    session.commit()  # 排版、压缩 Excel 时不用再占数据库连接
    filename = quote(f"{customer}_问题处理清单_{body.start}至{body.end}.xlsx", safe="")
    return Response(workbook(data, body.exclude, body.handler),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})
