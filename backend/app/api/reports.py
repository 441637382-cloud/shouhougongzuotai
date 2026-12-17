"""运营看板的维保报告。列表只查元数据，正文和数字分别保存。"""
from datetime import date, datetime, timezone
from typing import Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth import require_ops_viewer
from app.db import get_session
from app.metrics import report, report_ai, report_docx
from app.models import MaintenanceReport as Report, Staff
from app.tickets.sla import utc

router = APIRouter(prefix="/api/ops/reports", dependencies=[Depends(require_ops_viewer)])
CONFLICT = "别人刚改过这份报告，请重新打开再改"
FINAL = "已定稿的报告要先改回草稿"
META = (Report.id, Report.customer, Report.start, Report.end, Report.title, Report.status,
        Report.created_by, Report.created_at, Report.updated_by, Report.updated_at)


class Create(BaseModel):
    customer: str
    start: date
    end: date
    records: bool = True


class Highlight(BaseModel):
    title: str
    date: str
    background: str
    action: str
    result: str


class Suggestion(BaseModel):
    title: str
    text: str


class Standard(BaseModel):
    category: str
    hours: float = Field(ge=0, allow_inf_nan=False)


class Card(BaseModel):
    value: str | None = None
    note: str | None = None


class Content(BaseModel):
    title: str
    subtitle: str
    issuer: str
    report_date: str
    overview: str
    analysis: str
    highlights: list[Highlight]
    proactive: list[str]
    suggestions: list[Suggestion]
    closing: str
    standards: list[Standard]
    hidden: list[str]
    kpi_text: dict[str, Card]


class Version(BaseModel):
    version: int


class Save(Version):
    content: Content
    status: Literal["draft", "final"] | None = None


class Download(BaseModel):
    charts: dict[Literal["monthly", "categories", "ops"], str]


def _meta(row):
    return {col.key: getattr(row, col.key) for col in META} | {
        "created_at": utc(row.created_at), "updated_at": utc(row.updated_at)}


def _full(row):
    return dict(**_meta(row), version=row.version, data=row.data, content=row.content)


def _get(session, id):
    row = session.scalar(select(Report).where(Report.id == id, Report.deleted_at.is_(None))
                         .execution_options(populate_existing=True))
    if row is None:
        raise HTTPException(404, "找不到这份报告")
    return row


@router.get("")
def list_reports(customer: str = "", session: Session = Depends(get_session)):
    customer = customer.strip()
    query = select(*META).where(Report.deleted_at.is_(None)).order_by(Report.created_at.desc())
    if customer:
        query = query.where(Report.customer == customer)
    return dict(reports=[_meta(r) for r in session.execute(query)],
                suggested=report.suggested(session, customer) if customer else None)


@router.post("")
def create(body: Create, session: Session = Depends(get_session), staff: Staff = Depends(require_ops_viewer)):
    customer = body.customer.strip()
    if not customer or len(customer) > 100:
        raise HTTPException(422, "请填写客户简称，最多 100 字")
    period = report.ReportPeriod(body.start, body.end)
    if body.end > report.today():
        raise HTTPException(422, "结束日期不能晚于今天")
    data, items, clean = report.collect(session, customer, period, body.records)
    content = report_ai.content(data, items, clean)
    row = Report(customer=customer, start=body.start, end=body.end, records=body.records,
                 title=content["title"], data=data, content=content, created_by_id=staff.id, created_by=staff.name)
    session.add(row)
    session.commit()
    return _full(row)


@router.get("/{id}")
def detail(id: UUID, session: Session = Depends(get_session)):
    return _full(_get(session, id))


def _change(session, id, version, staff, **values):
    # 取数期间会释放连接；在写入那一刻再比较版本和删除标记，不能只在取数前检查。
    stmt = update(Report).where(Report.id == id, Report.version == version, Report.deleted_at.is_(None))
    affected = session.execute(stmt.values(**values, version=version + 1, updated_by=staff.name,
                                           updated_at=datetime.now(timezone.utc))
                               .execution_options(synchronize_session=False)).rowcount
    row = _get(session, id)
    if not affected:
        raise HTTPException(409, CONFLICT)
    result = _full(row)
    session.commit()
    return result


@router.put("/{id}")
def save(id: UUID, body: Save, session: Session = Depends(get_session), staff: Staff = Depends(require_ops_viewer)):
    changes = dict(title=body.content.title, content=body.content.model_dump(exclude_none=True))
    if body.status:
        changes["status"] = body.status
    return _change(session, id, body.version, staff, **changes)


@router.post("/{id}/refresh")
def refresh(id: UUID, body: Version, session: Session = Depends(get_session), staff: Staff = Depends(require_ops_viewer)):
    row = _get(session, id)
    if row.status == "final":
        raise HTTPException(409, FINAL)
    if row.version != body.version:
        raise HTTPException(409, CONFLICT)
    data, _, _ = report.collect(session, row.customer, report.ReportPeriod(row.start, row.end), row.records)
    standards = list(row.content["standards"])
    existing = {s["category"] for s in standards}
    standards.extend(s for s in data["standards"] if s["category"] not in existing)
    return _change(session, id, body.version, staff, data=data, content=dict(row.content, standards=standards))


@router.delete("/{id}")
def remove(id: UUID, session: Session = Depends(get_session)):
    result = session.execute(update(Report).where(Report.id == id, Report.deleted_at.is_(None))
                             .values(deleted_at=datetime.now(timezone.utc)))
    if not result.rowcount:
        raise HTTPException(404, "找不到这份报告")
    session.commit()
    return {"ok": True}


@router.post("/{id}/docx")
def download(id: UUID, body: Download, session: Session = Depends(get_session)):
    row = _get(session, id)
    clean = report.cleaner(session.scalars(select(Staff.name)))
    session.commit()
    filename = quote(f"{row.customer}_维保服务报告_{row.start}至{row.end}.docx", safe="")
    try:
        charts = {k: report_docx.png(v) for k, v in body.charts.items()}
    except ValueError as exc:
        raise HTTPException(422, "图表只支持每张不超过 3 MB 的 PNG 图片") from exc
    return Response(report_docx.document(row.data, row.content, charts, clean),
                    media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"})
