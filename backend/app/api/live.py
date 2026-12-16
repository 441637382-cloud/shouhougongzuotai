"""会话监控：今天（或下班时间、某一天）进来的会话，所有技术支持都能看。口径见 app/metrics/live.py。"""
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app import routing
from app.auth import current_staff
from app.db import get_session
from app.metrics import live
from app.models import Channel, Staff

router = APIRouter(prefix="/api/live")


@router.get("/conversations")
def conversations(
    range: Literal["today", "offhours", "yesterday", "day"] = "today",
    day: date | None = None,
    response_minutes: int = Query(30, ge=1, le=600, description="响应超时：超过这么多分钟（工作时间）才回或没回"),
    session_hours: int = Query(4, ge=1, le=240, description="会话超时：开了超过这么多小时（工作时间）"),
    staff: Staff = Depends(current_staff),
    session: Session = Depends(get_session),
) -> dict:
    data = live.monitor(session, range, day, response_minutes, session_hours)
    keys = routing.visible(session, staff)
    rows = []
    for row in data["rows"]:
        mine = any(h["id"] == str(staff.id) for h in row["handlers"])
        can_open = keys is None or mine or (Channel(row["channel"]), row["group_id"]) in keys
        # 别人的群只给群名、人和时间，不带客户说的话（和「发起会话」选群一样）
        rows.append({**row, "mine": mine, "can_open": can_open, "last_text": row["last_text"] if can_open else None})
    return {**data, "rows": rows}
