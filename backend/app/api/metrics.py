"""运营指标、按客户预览和下载问题处理清单。"""
import uuid
from datetime import date, datetime, timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.auth import require_ops_viewer
from app.config import settings
from app.db import get_session
from app.metrics import cache, dashboard, issues, labeling
from app.metrics.common import Period
from app.metrics.export import workbook
from app.models import Channel
from app.tickets.worktime import BEIJING

router = APIRouter(prefix="/api/ops/metrics", dependencies=[Depends(require_ops_viewer)])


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
    tasks: bool = True
    handler: bool = True
    exclude: set[str] = Field(default_factory=set)


def _metrics_key(period, team_id, ch, overdue_minutes):
    return ("metrics", period, team_id, ch, overdue_minutes, settings.metrics_exclude_groups,
            settings.ticket_holidays, settings.ticket_workdays)


def _customers_key(period, q, records=True, tasks=True):
    return cache.customers_key(period, q, records, tasks, settings.metrics_exclude_groups)


@router.get("")
def metrics(start: date, end: date, team: str = "", channel: str = "", overdue_minutes: int = Query(30, ge=0)):
    period = Period(start, end)
    try:
        team_id = uuid.UUID(team) if team else None
        ch = Channel(channel) if channel else None
    except ValueError as exc:
        raise HTTPException(422, "请检查组和渠道") from exc
    return cache.get(_metrics_key(period, team_id, ch, overdue_minutes),
                     lambda session: dashboard.build(session, period, team_id, ch, overdue_minutes))


@router.get("/customers")
def customers(start: date, end: date, q: str = "", records: bool = True, tasks: bool = True):
    period = Period(start, end)
    return cache.get(_customers_key(period, q, records, tasks),
                     lambda session: issues.customer_list(session, period, q, records, tasks))


def warm(now=None):
    """网页默认打开的两份：运营指标「近 7 天（不含今天）」、客户问题清单「近一年」（和 web/src/ops/metrics 的默认一致）。"""
    today = (now or datetime.now(BEIJING)).astimezone(BEIJING).date()
    week = Period(today - timedelta(days=7), today - timedelta(days=1))
    year = Period(today - timedelta(days=364), today)
    return cache.warm([
        (_metrics_key(week, None, None, 30), lambda session: dashboard.build(session, week, None, None, 30)),
        (_customers_key(year, ""), lambda session: issues.customer_list(session, year, "")),
    ], now)


@router.get("/issues")
def preview(customer: str, start: date, end: date, records: bool = True, tasks: bool = True,
            session: Session = Depends(get_session)):
    return issues.preview(session, Period(start, end), _customer(customer), records, tasks)


@router.post("/issues/label")
def label(body: Selection, session: Session = Depends(get_session)):
    ids = issues.pending_ids(session, Period(body.start, body.end), _customer(body.customer))
    labeling.enqueue(ids)
    return {"queued": len(ids)}  # 这家客户在排队的会话数，重复点也一样


@router.post("/issues/export")
def export(body: Export, session: Session = Depends(get_session)):
    customer = _customer(body.customer)
    data = issues.preview(session, Period(body.start, body.end), customer, body.records, body.tasks)
    session.commit()  # 排版、压缩 Excel 时不用再占数据库连接
    filename = quote(f"{customer}_问题处理清单_{body.start}至{body.end}.xlsx", safe="")
    return Response(workbook(data, body.exclude, body.handler),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})
