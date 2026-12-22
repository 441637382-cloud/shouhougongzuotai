"""每周请同事看一批 AI 建议。抽样按提问时间，周一的批次评上周的消息。

按产品线分（泡泡 #86 姜瑜）：有数、知数的给 BI 组的人评，数据中台的给中台组、中台运维的人评，别的组不熟这个产品判断不了；
都不给当时回这条的人。产品认不出时按回这条的人所在的组猜，评的人发现分错了可以转给另一组（move）。
"""
import logging
import random
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import db
from app import knowledge_owners
from app.ai import reflow
from app.config import settings
from app.metrics.common import Directory, PRODUCT_LABELS, S, WORKBENCH, midnight, product_key, ratio
from app.models import BlindReview, Message, Role, Staff, Suggestion, SyncCursor
from app.tickets.worktime import BEIJING

log = logging.getLogger(__name__)


def monday(now: datetime) -> date:
    today = now.astimezone(BEIJING).date()
    return today - timedelta(days=today.weekday())


def _can_review(person: Staff) -> bool:
    # 离开、今天没上线都不等于离职。只开单点登录时，要有已绑定的公司账号。
    return (person.active and person.role != Role.DEVELOPER and person.team is not None and not person.team.is_dev
            and ((settings.password_login and bool(person.password_hash))
                 or (settings.sso_enabled and person.sso_account is not None)))


LINES = {"bi": "BI 组", "ed": "中台组"}
REALIGN_KEY = "blind_review_line_once"


def line_of_team(team) -> str | None:
    """评审人的产品线：组名带「中台」的（含中台运维）是 ed，带 BI、有数、知数的是 bi。"""
    name = team.name if team else ""
    if "中台" in name:
        return "ed"
    if any(k in name.upper() for k in ("BI", "有数", "知数")):
        return "bi"
    return None


def pick(reviewers: list[Staff], line: str | None, handler: str, loads: Counter, skip: str | None = None) -> Staff | None:
    """这条产品线里活最少的一位（不是回这条的人）；这条线没人能评时，退回给别的线的人。"""
    others = [p for p in reviewers if p.name not in (handler, skip)]
    same = [p for p in others if line and line_of_team(p.team) == line]
    pool = same or others
    return min(pool, key=lambda p: loads[p.name]) if pool else None


def sample(session: Session, week_start: date, size: int = 50) -> int:
    week = week_start.isoformat()
    key = "blind_review:" + week
    if (size <= 0 or session.get(SyncCursor, key) is not None
            or session.scalar(select(BlindReview.id).where(BlindReview.week == week).limit(1))):
        return 0
    staff = list(session.scalars(select(Staff)))
    teams = {p.name: p.team for p in staff}
    reviewers = [p for p in staff if _can_review(p)]
    if not reviewers:
        return 0
    s, m = Suggestion, Message
    stmt = (select(s.id, s.handled_by, s.products, m.channel, m.group_id, m.group_name)
            .join(m, m.id == s.message_id)
            .where(m.sent_at >= midnight(week_start - timedelta(days=7)), m.sent_at < midnight(week_start),
                   m.recalled_at.is_(None), s.content.is_not(None), s.content != "",
                   or_(s.status == S.ANSWERED, and_(s.status.in_(WORKBENCH), s.reply_kind == "answer"))))
    directory = Directory(session)
    pool = [r for r in session.execute(stmt) if not directory.excluded((r.channel, r.group_id), r.group_name)]
    random.shuffle(pool)
    random.shuffle(reviewers)
    loads, batch = Counter(), []
    for row in pool:
        handler = (row.handled_by or "").strip()
        line = knowledge_owners.line_of_products(row.products) or line_of_team(teams.get(handler))
        person = pick(reviewers, line, handler, loads)
        if person is None:
            continue
        loads[person.name] += 1
        batch.append(BlindReview(week=week, suggestion_id=row.id, reviewer=person.name, line=line))
        if len(batch) >= size:
            break
    if not batch:
        return 0
    # 定时和手动可能撞在一起，两次随机抽的编号未必重合。用周一日期抢同一行，跟分派一起提交。
    try:
        with session.begin_nested():
            session.add(SyncCursor(key=key, value=str(len(batch))))
            session.flush()
    except IntegrityError:
        return 0
    session.add_all(batch)
    session.commit()
    log.info("盲评 %s 分派 %d 条", week, len(batch))
    return len(batch)


def realign_once(session: Session) -> int:
    """上线前这周已经按「请别组同事评」分出去、还没评的，按产品线重新分一次（只跑一次）；评过的和以前几周的不动。"""
    if session.get(SyncCursor, REALIGN_KEY) is not None:
        return 0
    week = session.scalar(select(BlindReview.week).order_by(BlindReview.week.desc()).limit(1))
    staff = list(session.scalars(select(Staff)))
    teams = {p.name: p.team for p in staff}
    reviewers = [p for p in staff if _can_review(p)]
    loads = Counter(session.scalars(select(BlindReview.reviewer).where(BlindReview.week == week)))
    moved = 0
    for review, products, handled_by in session.execute(
            select(BlindReview, Suggestion.products, Suggestion.handled_by)
            .join(Suggestion, Suggestion.id == BlindReview.suggestion_id)
            .where(BlindReview.week == week, BlindReview.verdict.is_(None), BlindReview.line.is_(None))
            .order_by(BlindReview.id)).all():
        handler = (handled_by or "").strip()
        review.line = knowledge_owners.line_of_products(products) or line_of_team(teams.get(handler))
        if review.line is None or line_of_team(teams.get(review.reviewer)) == review.line:
            continue
        person = pick(reviewers, review.line, handler, loads)
        if person is None or line_of_team(person.team) != review.line:  # 这条线没有别人能评：留给原来的人
            continue
        loads[review.reviewer] -= 1
        loads[person.name] += 1
        review.reviewer = person.name
        moved += 1
    session.add(SyncCursor(key=REALIGN_KEY, value=str(moved)))
    session.commit()
    return moved


def move(session: Session, review: BlindReview, line: str) -> Staff | None:
    """评的人说这条是另一条产品线的：转给那条线这一批里活最少的人（不给回这条的人、不转回自己）。没人能接返回 None。"""
    handler = (session.scalar(select(Suggestion.handled_by).where(Suggestion.id == review.suggestion_id)) or "").strip()
    reviewers = [p for p in session.scalars(select(Staff)) if _can_review(p) and line_of_team(p.team) == line]
    loads = Counter(session.scalars(select(BlindReview.reviewer).where(BlindReview.week == review.week)))
    person = pick(reviewers, line, handler, loads, skip=review.reviewer)
    if person is not None:
        review.reviewer, review.line = person.name, line
    return person


def check_week(now: datetime | None = None) -> int:
    """周一 9 点自动抽。后台周一没跑起来的，周二当天补抽；再晚就不自动抽了（比如周五才上线，不要临时给大家派活），
    管理员可以在运营看板上手动抽。"""
    now = (now or datetime.now(BEIJING)).astimezone(BEIJING)
    if not settings.blind_review_enabled or (now.weekday() == 0 and now.hour < 9) or now.weekday() > 1:
        return 0
    with db.SessionLocal() as session:
        return sample(session, monday(now), settings.blind_review_size)


def _counts(week, rows):
    counts = Counter(row.verdict for row in rows)
    judged = len(rows) - counts[None]
    return dict(week=week, total=len(rows), judged=judged,
                **{key: counts[key] for key in ("send", "tweak", "partial", "wrong", "unsure")},
                ai_cannot_rate=ratio(counts["partial"] + counts["wrong"], judged - counts["unsure"]),
                adopted_rate=ratio(sum(reflow.adopted(row) for row in rows), len(rows)))


def summary(session: Session, weeks: int) -> dict:
    b, s = BlindReview, Suggestion
    recent = list(session.scalars(select(b.week).distinct().order_by(b.week.desc()).limit(weeks)))
    by_week, products = defaultdict(list), defaultdict(list)
    for row in session.execute(select(b.week, b.verdict, s.products, s.adoption, s.same_meaning, s.reply_kind, s.status)
                               .join(s, s.id == b.suggestion_id).where(b.week.in_(recent))):
        by_week[row.week].append(row)
        if row.week == recent[0]:
            products[product_key(row.products)].append(row)
    return {"weeks": [_counts(w, by_week[w]) for w in recent],
            "products": [dict(key=k, label=label, **_counts(recent[0], products[k]))
                         for k, label in PRODUCT_LABELS.items() if k in products]}
