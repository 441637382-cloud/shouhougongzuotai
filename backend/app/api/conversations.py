"""按群翻看完整聊天记录：客户和员工的发言、图片文件等都在，客户消息附带 AI 建议。"""

import logging
import threading
from time import monotonic
from types import SimpleNamespace
import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import case, and_, delete, distinct, func, or_, select, update
from sqlalchemy.orm import Session, aliased, lazyload

from datetime import date, datetime, time, timedelta, timezone

from app import knowledge_owners, mentions, our_accounts, quotes, reach, routing, rowlock, send_queue
from app.ai import duty, followup, products, reflow
from app.ai.reply_kind import kind_of
from app.api.sending import task_out
from app.api.suggestions import OPEN, record_reply
from app.auth import current_staff, not_developer, require_admin
from app.db import get_session
from app.models import (OPEN_SUGGESTION, Attachment, Channel, Conversation, ConversationHandler, ConversationJoin,
                        ConversationTakeover, TransferUnread, CustomerGroupLink, GroupLineOwner, GroupName, GroupOwner, GroupProduct, GroupStar,
                        Message, MessageType, Role, SendAgent, SendStatus, SendTask, Staff, Suggestion, SuggestionStatus, Team,
                        WecomFriend)
from app.schemas import (AssignIn, AttachmentOut, ConversationEndOut, ConversationOut, ConversationSearchOut, ConversationStartOut,
                         DirectoryGroupOut, EndIn, SenderOption,
                         GroupNameIn, GroupNameOut, GroupOut, GroupStarIn, HandlerOut, LineOwnerIn, TeamBrief,
                         InboxItem, MemberOut, MessageOut, OwnerIn, SendIn, SendTaskOut, SingleChatOut, StaffBrief,
                         SuggestionOut,
                         TakeoverOut, TakeOverResult, ConversationJoinOut, InviteIn, AssistIn)

router = APIRouter(prefix="/api", dependencies=[Depends(current_staff)])
log = logging.getLogger(__name__)

S = SuggestionStatus
TODO = [S.GENERATING, S.READY, S.FAILED]


def _unlinked_pending(session: Session) -> dict[tuple, int]:
    """直接在会话里发的、发送失败或被取消、还要人处理的消息数（按群）。"""
    rows = session.execute(
        select(SendTask.channel, SendTask.group_id, func.count(SendTask.id))
        .where(SendTask.suggestion_id.is_(None), SendTask.replaced_by.is_(None),
               SendTask.status.in_(send_queue.NEEDS_ACTION))
        .group_by(SendTask.channel, SendTask.group_id)
    )
    return {(c, g): n for c, g, n in rows}


def _aware(at: datetime) -> datetime:
    """库里读出来的时间：MySQL 带 UTC，SQLite 不带；不带的当 UTC。"""
    return at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at


def _brief(staff: Staff | None) -> StaffBrief | None:
    return StaffBrief.model_validate(staff) if staff else None


def _handler_outputs(session: Session, conv: Conversation | None, names: dict[uuid.UUID, str],
                     sides: dict[uuid.UUID, str] | None = None, pair: routing.DutyPair | None = None,
                     viewer: Staff | None = None, owner_rows: routing.OwnerRows | None = None) -> list[HandlerOut]:
    result = []
    for row in routing.handler_rows(conv):
        tid = routing.slot_team(session, row)
        side = sides.get(tid) if sides is not None else routing.row_side(session, row, pair)
        out = HandlerOut(id=row.staff_id, name=row.staff.name, team_id=tid, team_name=names.get(tid),
                         side=side, assigned_at=row.assigned_at, assist=row.assist)
        if viewer is not None and row.staff_id == viewer.id and not row.assist:
            out.slot_owner = _brief(_slot_owner(session, conv, tid, owner_rows))
        result.append(out)
    return result


def _team_name(session: Session, team_id: uuid.UUID | None) -> str | None:
    team = session.get(Team, team_id) if team_id else None
    return team.name[:32] if team else None


def _slot_owner(session: Session, conv: Conversation, team_id: uuid.UUID | None,
                rows: routing.OwnerRows | None = None) -> Staff | None:
    """这一份原本该谁：这个组在这个群的负责人（中台组那份是中台组的负责人，不是整个群的负责人）；
    不按组分的群看群负责人。泡泡 #77 魏璐璐：广州公交中台组那份负责人华柄印不在转给她，
    列表却写「替张鸿运」（整个群的负责人，中台运维的），以为分错了。"""
    team = session.get(Team, team_id) if team_id else None
    if team is None:
        return routing.owner_of(session, conv.channel, conv.group_id, rows)
    return routing.team_owner(session, conv.channel, conv.group_id, team, rows)


def _my_side(session: Session, conv: Conversation, staff: Staff, sides: dict[uuid.UUID, str]) -> str | None:
    row = routing.handler_for(conv, staff.id)
    return sides.get(routing.slot_team(session, row)) if row else None


@router.get("/updates")
def updates(
    staff: Staff = Depends(current_staff),
    channel: Channel | None = None,
    group_id: str | None = Query(None, max_length=128, description="页面正开着的群：另外返回这个群自己的版本号 group"),
    session: Session = Depends(get_session),
) -> dict:
    """工作台有没有新变化：新消息、AI 建议生成完或被处理、会话开始结束或转人。

    页面每两秒问一次：version 变了才去刷新群列表；带上正开着的群时另给 group，只有这个群变了
    才重拉它的聊天记录和工单（12-07 以前任何一个群来消息，所有人的页面都把当前群整个重拉一遍）。
    一个人退出时，最后一次分配时间可能没变，所以也比较进行中的处理人数。
    """
    from app.models import Ticket

    columns = [Message.received_at, Suggestion.updated_at, Ticket.updated_at,
               Conversation.opened_at, ConversationHandler.assigned_at, Conversation.ended_at]
    count = select(func.count(ConversationHandler.staff_id)).join(Conversation).where(Conversation.ended_at.is_(None))
    # 同设备其他页和其他设备确认后，沿用原有列表轮询刷新。只按本人主键前缀计数。
    unread = select(func.count()).select_from(TransferUnread).where(TransferUnread.staff_id == staff.id)
    stamps = session.execute(select(*(select(func.max(c)).scalar_subquery() for c in columns),
                                    count.scalar_subquery(), unread.scalar_subquery())).one()
    out = {"version": "|".join(str(t or "") for t in stamps)}
    if channel and group_id:
        out["group"] = _group_version(session, channel, group_id)
    return out


def _group_version(session: Session, channel: Channel, group_id: str) -> str:
    """一个群的聊天记录页会变的东西：消息（新来、撤回、图片文件下载好）、AI 建议、会话开始结束和转人、「我来接」、拉人一起处理、
    工作台发出的消息（排队、发出、失败、撤回、修改）、这个群的工单。都只按这个群查，走群 id 的索引。"""
    from app.models import Ticket, TicketLink

    in_group = (Message.channel == channel, Message.group_id == group_id)
    tasks = (SendTask.channel == channel, SendTask.group_id == group_id)
    linked = select(TicketLink.ticket_id).where(TicketLink.channel == channel, TicketLink.group_id == group_id)
    parts = [
        select(func.count(Message.id)).where(*in_group),
        select(func.max(Message.received_at)).where(*in_group),
        select(func.max(Message.recalled_at)).where(*in_group),
        select(func.max(Message.reactions_at)).where(*in_group),  # 钉钉里有人点了或取消表情回应
        select(func.count(Message.attachment_id)).where(*in_group),  # 图片、文件下载好了
        select(func.count(Message.media_error)).where(*in_group),
        # 图片识别完（成功、失败都记时间）：不算进来的话「识别中…」要等兜底刷新才变（泡泡 #52 魏璐璐）
        select(func.max(Attachment.extracted_at)).join(Message, Message.attachment_id == Attachment.id).where(*in_group),
        select(func.max(Suggestion.updated_at)).join(Message, Message.id == Suggestion.message_id).where(*in_group),
        *(select(func.max(c)).where(Conversation.channel == channel, Conversation.group_id == group_id)
          for c in (Conversation.opened_at, Conversation.ended_at)),
        *(select(value).join(Conversation).where(Conversation.channel == channel, Conversation.group_id == group_id,
                                                Conversation.ended_at.is_(None))
          for value in (func.max(ConversationHandler.assigned_at), func.count(ConversationHandler.staff_id))),
        select(func.max(ConversationTakeover.at)).where(ConversationTakeover.channel == channel,
                                                        ConversationTakeover.group_id == group_id),
        select(func.max(ConversationJoin.at)).where(ConversationJoin.channel == channel, ConversationJoin.group_id == group_id),
        select(func.count(SendTask.id)).where(*tasks),
        *(select(func.max(c)).where(*tasks)
          for c in (SendTask.created_at, SendTask.claimed_at, SendTask.finished_at, SendTask.retry_at,
                    SendTask.recall_requested_at, SendTask.recall_claimed_at, SendTask.recall_finished_at, SendTask.edited_at)),
        select(func.count(SendTask.id)).where(*tasks, SendTask.status.in_(send_queue.PENDING)),
        select(func.max(Ticket.updated_at)).where(
            or_(and_(Ticket.channel == channel, Ticket.group_id == group_id), Ticket.id.in_(linked))),
    ]
    stamps = session.execute(select(*(p.scalar_subquery() for p in parts))).one()
    return "|".join(str(t if t is not None else "") for t in stamps)


ALERT_OVERLAP = timedelta(seconds=3)  # 往前多看几秒：刚好在边界上提交的消息不漏，页面按 id 去重
ALERT_LOOKBACK = timedelta(hours=2)  # 电脑睡了一晚再打开，不把一晚上的消息都报一遍
ALERT_LIMIT = 50


def _preview(m: Message) -> str:
    text = (quotes.own_text(m.content) or "[消息]") if m.msg_type == MessageType.TEXT else m.content
    text = " ".join((text or "").split())
    return text if len(text) <= 80 else text[:80] + "…"


def _latest_group_name(session: Session, channel: Channel, group_id: str) -> str | None:
    return session.scalar(
        select(Message.group_name)
        .where(Message.channel == channel, Message.group_id == group_id, Message.group_name.is_not(None))
        .order_by(Message.sent_at.desc()).limit(1)
    )


@router.get("/alerts")
def alerts(
    after: datetime | None = Query(None, description="上次返回的 now；不带时只返回现在的时间，作为起点"),
    staff: Staff = Depends(current_staff),
    session: Session = Depends(get_session),
) -> dict:
    """新消息提醒：工作台不在眼前时（标签页在后台、浏览器窗口不在最前），页面每几秒问一次，
    有新的就在标签页标题和图标上显示数字、弹桌面通知。

    只报要我处理的：
    - 分给我的会话里客户发来的新消息（要回复的、有 AI 建议记录的；撤回的不算）；
    - 新分给我、转给我的会话（我自己发起的不算）；
    - 我手上的会话被别人「我来接」接走了；
    - 管理员另外报还没分给人、等他手动分配的会话里的新消息。管理员不因为所有群的消息都被提醒。
    """
    now = datetime.now(timezone.utc)
    if after is None:
        return {"now": now, "items": []}
    if after.tzinfo is None:
        after = after.replace(tzinfo=timezone.utc)
    since = max(after - ALERT_OVERLAP, now - ALERT_LOOKBACK)
    admin = staff.role == Role.ADMIN

    rows = session.execute(
        select(Message, Suggestion.created_at, Suggestion.duty_at, Suggestion.duty)
        .join(Suggestion, Suggestion.message_id == Message.id)
        .where(or_(Suggestion.created_at > since, Suggestion.duty_at > since),
               or_(Suggestion.duty.is_(None), Suggestion.duty != "pending"), Message.recalled_at.is_(None))
        .order_by(Suggestion.created_at.desc())
        .limit(500)
    ).all()
    convs: dict[tuple, Conversation] = {}
    group_ids = {m.group_id for m, _, _, _ in rows}
    if group_ids:
        for c in session.scalars(select(Conversation).where(Conversation.ended_at.is_(None),
                                                            Conversation.group_id.in_(group_ids))):
            convs[(c.channel, c.group_id)] = c

    sides = routing.team_sides(session)  # 配了运维搭档的组各算哪一边；没配就是空的

    items: list[dict] = []
    for m, created_at, duty_at, assigned_duty in rows:
        at = duty_at or created_at
        conv = convs.get((m.channel, m.group_id))
        if staff.id in routing.handlers(conv):
            my_side = _my_side(session, conv, staff, sides)
            if my_side and assigned_duty in ("support", "ops") and my_side != assigned_duty:
                continue  # 这一轮归对方那边，不报给我
            kind = "message"
        elif admin and conv is not None and not routing.handlers(conv):
            kind = "unassigned"
        else:
            continue
        items.append({"id": str(m.id), "kind": kind, "channel": m.channel, "group_id": m.group_id,
                      "group_name": m.group_name, "sender_name": m.sender_name, "preview": _preview(m), "at": at})

    # 新分给我、转给我的会话：同一个群这次已经报了客户消息的（客户发消息时分来的）不再另报
    reported = {(i["channel"], i["group_id"]) for i in items}
    assigned = session.execute(select(Conversation.id, Conversation.channel, Conversation.group_id,
                                      Conversation.started_by, Conversation.opened_at, ConversationHandler.assigned_at)
        .join(ConversationHandler).where(Conversation.ended_at.is_(None), ConversationHandler.staff_id == staff.id,
                                         ConversationHandler.assigned_at > since)).all()
    took = set(session.scalars(select(ConversationTakeover.conversation_id).where(
        ConversationTakeover.by_id == staff.id, ConversationTakeover.at > since))) if assigned else set()
    for c in assigned:
        key = (c.channel, c.group_id)
        if key in reported or c.started_by == staff.name or c.id in took:  # 自己发起的、自己「我来接」的不报
            continue
        preview = ""
        if sides:  # 分技术支持和运维的群：AI 还没判完分工时先不报，判完了说清为什么分给他
            pending = session.scalar(select(Suggestion.id).join(Message, Message.id == Suggestion.message_id).where(
                Message.channel == c.channel, Message.group_id == c.group_id, Message.sent_at >= c.opened_at,
                Suggestion.duty == "pending", Suggestion.status.in_(OPEN_SUGGESTION)).limit(1))
            if pending:
                continue
        join = session.scalar(select(ConversationJoin).where(ConversationJoin.conversation_id == c.id,
                              ConversationJoin.staff_id == staff.id, ConversationJoin.at >= c.assigned_at)
                              .order_by(ConversationJoin.at.desc()).limit(1))
        if join and join.kind == "transfer" and join.by_id == staff.id:
            continue  # 自己转给自己（接过来）不报
        if join:
            if join.kind == "invite":
                preview = f"{join.by_name} 拉你一起处理"
            elif join.kind == "assist":
                preview = f"{join.by_name} 请你协助"
            elif join.kind == "transfer":
                preview = f"{join.by_name} 把会话转给你"
            elif join.kind == "away_switch":
                preview = f"{join.from_name or '原来处理的人'} 不在线，客户的新消息转给你"
            elif join.kind == "ai_switch":
                preview = f"AI 判断{join.reason}，转给你" if join.side == "support" and join.reason else "AI 判断是运维问题，转给你"
            else:
                preview = f"AI 判断这一轮要{'运维' if join.side == 'ops' else '技术支持'}处理，拉你一起处理"
        at = c.assigned_at
        items.append({"id": f"assigned-{c.id}-{at.isoformat()}", "kind": "assigned", "channel": c.channel,
                      "group_id": c.group_id, "group_name": None, "sender_name": None, "preview": preview, "at": at})
    # 我手上的会话被别人「我来接」接走了
    for t in session.scalars(select(ConversationTakeover).where(
            ConversationTakeover.from_id == staff.id, ConversationTakeover.at > since)):
        items.append({"id": f"taken-{t.id}", "kind": "taken", "channel": t.channel, "group_id": t.group_id,
                      "group_name": None, "sender_name": t.by_name, "preview": f"{t.by_name} 接走了这个会话", "at": t.at})
    items.sort(key=lambda i: i["at"], reverse=True)
    items = items[:ALERT_LIMIT]
    names: dict[tuple, str | None] = {}
    for i in items:
        if not i["group_name"]:
            key = (i["channel"], i["group_id"])
            if key not in names:
                names[key] = _latest_group_name(session, *key)
            i["group_name"] = names[key]
    return {"now": now, "items": items}


GROUP_ROWS_TTL = 10.0  # 群列表共用的那份最多用这么久：下面比的几个数管不到的改动（如撤回）最晚这么久后显示
_rows_lock = threading.Lock()
_rows_cache: dict[Channel | None, tuple[str, float, list[tuple]]] = {}


def _group_rows(session: Session, channel: Channel | None) -> list[tuple]:
    """每个群最新的一条消息（群名、预览）、消息数、待处理数，最近有消息的在前。

    所有人看到的都一样，又是群列表里最重的一条查询（12-16 线上每次约 0.2 秒）：消息、建议没变就存一份大家共用。
    后台一有变化，开着的页面几乎同时来拉群列表，第一个去查，其余的等它查完直接用。"""
    # 这几行只和消息、AI 建议有关：最新收到的消息、最近改过的建议、两者条数（删了也会变）
    version = "|".join(str(v or "") for v in session.execute(select(
        select(func.max(Message.received_at)).scalar_subquery(), select(func.max(Suggestion.updated_at)).scalar_subquery(),
        select(func.count(Message.id)).scalar_subquery(), select(func.count(Suggestion.id)).scalar_subquery())).one())
    with _rows_lock:
        hit = _rows_cache.get(channel)
        if hit is not None and hit[0] == version and monotonic() - hit[1] < GROUP_ROWS_TTL:
            return hit[2]
        rows = [tuple(r) for r in session.execute(_group_rows_query(channel))]
        _rows_cache[channel] = (version, monotonic(), rows)
        return rows


def _group_rows_query(channel: Channel | None):
    # 待处理数：客户发来、我方还没回的消息条数（连发几句各算一条：并进同一轮建议的，那一轮没处理就都算），
    # 加上工作台没发出去的回复。我方在群里一回话，之前的都记为已回复，数字清零（见 app/answered.py）
    lead = aliased(Suggestion)
    stats = (
        select(
            Message.channel, Message.group_id,
            func.max(Message.sent_at).label("last_at"),
            func.count(Message.id).label("total"),
            func.count(case((or_(Suggestion.status.in_(TODO), Suggestion.send_status.in_(send_queue.NEEDS_ACTION),
                    and_(Suggestion.status == S.MERGED, lead.status.in_(TODO))), Suggestion.id))
            ).label("pending"),
        )
        .outerjoin(Suggestion, Suggestion.message_id == Message.id)
        .outerjoin(lead, lead.id == Suggestion.merged_into)
        .group_by(Message.channel, Message.group_id)
    )
    if channel:
        stats = stats.where(Message.channel == channel)
    stats = stats.subquery()
    # 每个群最新的一条消息（取群名、预览）。只取要显示的几列：整行会带上原始报文（平均 1.3KB），
    # 每次两百多个群，12-07 正式环境光这一处每分钟就从数据库搬 22MB 回来变成 Python 对象
    return (
        select(Message.channel, Message.group_id, Message.group_name, Message.is_external_group, Message.sent_at,
               Message.msg_type, Message.content, stats.c.total, stats.c.pending)
        .join(stats, and_(Message.channel == stats.c.channel, Message.group_id == stats.c.group_id,
                          Message.sent_at == stats.c.last_at))
        .order_by(stats.c.last_at.desc(), Message.id)
    )


@router.put("/groups/star")
def set_group_star(body: GroupStarIn, staff: Staff = Depends(current_staff), session: Session = Depends(get_session)):
    """只改变当前用户的星标，不调用收发、已读或分配逻辑。"""
    from app.channels.wecom import single
    channel, gid = body.channel, body.group_id
    routing.ensure_access(session, staff, channel, gid)
    # 与列表一致，兼容刚开会话、首条消息尚未存档的企微单聊。
    known = session.scalar(select(Message.group_id).where(
        Message.channel == channel, Message.group_id == gid).limit(1))
    if known != gid:
        conv = routing.current(session, channel, gid) if channel == Channel.WECOM and single.parse(gid) else None
        if not conv or conv.group_id != gid:
            raise HTTPException(404, "会话不存在")
    if reach.unreachable(session, channel, gid, network=False) and not routing.handlers(routing.current(session, channel, gid)):
        raise HTTPException(403, "会话已不可见")
    # 同一用户的并发操作串行化，重复 PUT 幂等。只锁当前员工，不锁会话或消息。
    session.scalar(select(Staff.id).where(Staff.id == staff.id).with_for_update())
    row = session.get(GroupStar, (staff.id, channel, gid), with_for_update=True)
    if body.starred and row is None:
        session.add(GroupStar(staff_id=staff.id, channel=channel, group_id=gid))
    elif not body.starred and row is not None:
        session.delete(row)
    session.commit()
    return {"starred": body.starred}


def _transfers(staff_id):
    # 绑定本次接手时间，转走后自动分回不能复活旧标记；已结束会话也不参与。
    return (select(Conversation.channel, Conversation.group_id, TransferUnread.transfer_id, TransferUnread.assigned_at)
            .select_from(TransferUnread)
            .join(Conversation, Conversation.id == TransferUnread.conversation_id)
            .join(ConversationHandler, and_(ConversationHandler.conversation_id == Conversation.id,
                                            ConversationHandler.staff_id == TransferUnread.staff_id,
                                            ConversationHandler.assigned_at == TransferUnread.assigned_at))
            .where(TransferUnread.staff_id == staff_id, Conversation.ended_at.is_(None)))


@router.post("/conversations/transfer-read/{transfer_id}", status_code=204)
def read_transfer(transfer_id: uuid.UUID, staff: Staff = Depends(current_staff),
                  session: Session = Depends(get_session)):
    # 旧设备迟到回执和其他人传来的编号一律无效，不透露该编号是否存在。
    # 先定位主键再与转交按同一主键串行，避免按事件索引删除和主键更新锁序相反。
    mine = (TransferUnread.staff_id == staff.id, TransferUnread.transfer_id == transfer_id)
    cid = session.scalar(select(TransferUnread.conversation_id).where(*mine))
    if cid is not None:
        current = session.get(TransferUnread, (staff.id, cid), with_for_update=True, populate_existing=True)
        if current is not None and current.transfer_id == transfer_id:
            session.execute(delete(TransferUnread).where(*mine, TransferUnread.conversation_id == cid))
    session.commit()


@router.get("/groups", response_model=list[GroupOut])
def list_groups(
    view: Literal["todo", "unassigned", "all", "starred"] = "all",
    channel: Channel | None = None,
    q: str | None = Query(None, max_length=100, description="按群名搜索"),
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    staff: Staff = Depends(current_staff),
    session: Session = Depends(get_session),
) -> list[GroupOut]:
    """有消息的群，最近有消息的在前。管理员看全部；其他人只看自己负责的群和正在替别人处理的群。

    view=todo：待处理。分给我、还没结束的会话都在（客户消息都回完了也在，等我结束）；
    有没回复的客户消息、没发出去的回复的排在前面。管理员另外还看所有有待处理消息的群。
    view=starred：当前人员仍有权访问的个人关注，保留原始顺序。
    view=unassigned：有进行中的会话、但还没分给人的群（没指定负责人），等管理员分配。
    """
    lead = aliased(Suggestion)
    send_queue.expire_stale_if_due(session)
    unlinked = _unlinked_pending(session)
    groups: dict[tuple, GroupOut] = {}
    for m_channel, m_group_id, name, external, sent_at, msg_type, content, total, pending in _group_rows(session, channel):
        key = (m_channel, m_group_id)
        if key in groups:  # 同一时刻多条消息时只取一条
            continue
        groups[key] = GroupOut(channel=m_channel, group_id=m_group_id, group_name=name,
                               is_external_group=external, last_message_at=sent_at,
                               last_content=(quotes.own_text(content) or "[消息]") if msg_type == MessageType.TEXT else content, message_count=total,
                               pending_count=pending + unlinked.get(key, 0))
    if channel in (None, Channel.WECOM):
        _add_fresh_singles(session, groups)
    keys = routing.visible(session, staff)
    if keys is not None:
        groups = {k: g for k, g in groups.items() if k in keys}
    # 必须在权限过滤之后、截断之前取交集。不能将个人状态写入共享行缓存。
    stars = set(session.execute(select(GroupStar.channel, GroupStar.group_id).where(GroupStar.staff_id == staff.id)))
    if view == "starred":
        groups = {k: g for k, g in groups.items() if k in stars}
    for key, group in groups.items():
        group.starred = key in stars
    open_convs, ended = _open_and_ended(session)
    if view == "todo":
        # 先按待处理筛掉用不上的群，下面逐群算负责人、处理人、分工数字的只算留下的（12-18 一次群列表 0.3 秒 CPU，
        # 大半花在最后被筛掉的群上）。和最后的 todo() 同一个条件：分工数字只在自己处理的群里调整，不影响去留
        admin = staff.role == Role.ADMIN

        def wanted(key: tuple, g: GroupOut) -> bool:
            conv = open_convs.get(key)
            if conv is not None and routing.handler_for(conv, staff.id) is not None:
                return True
            return bool(g.pending_count) and (admin or conv is None)

        groups = {k: g for k, g in groups.items() if wanted(k, g)}
    groups = _drop_unreachable(session, groups, open_convs)
    from app.channels.wecom import single
    single_info = single.outputs(session, groups.keys())
    owner_rows = routing.OwnerRows(session)
    owners = {k: o.owner for k, o in owner_rows.group.items()}
    line_owners = {k: o.owner for k, o in owner_rows.line.items()}
    manual_products = {(p.channel, p.group_id): p.products for p in session.scalars(select(GroupProduct))}
    # 分技术支持和运维的组各算哪一边：一次查完，不逐群查群里有哪些发送号（那会查企业微信成员名单）
    sides = routing.team_sides(session)
    team_names = dict(session.execute(select(Team.id, Team.name)).all())
    # 只调整当前处理人的分工消息；每条客户消息单独计数，合并项跟随主建议。
    my_sides = {}
    if sides and staff.role != Role.ADMIN:
        for key, conv in open_convs.items():
            if key in groups and (side := _my_side(session, conv, staff, sides)):
                my_sides[key] = side
    split_by_group = {}
    if my_sides:
        # 只取下面要用的几列，只取这几个会话里最早开始的那个以后的消息（更早的下面本来就跳过）。12-18 17:30 BI 运维
        # 胡耀民手上 33 个会话，整行连全部历史一次搬 2246 行（消息原始报文、建议全部字段），他刷一次群列表占后台
        # 2 秒多 CPU；后台只有一个进程，所有人切群、加载消息都跟着等 3–5 秒
        since = min(_aware(open_convs[k].opened_at) for k in my_sides) - timedelta(seconds=2)
        rows = session.execute(
            select(Message.channel, Message.group_id, Message.sent_at,
                   Suggestion.status, Suggestion.send_status, Suggestion.duty, Suggestion.sides_done,
                   lead.id, lead.status, lead.duty, lead.sides_done)
            .join(Suggestion, Suggestion.message_id == Message.id)
            .outerjoin(lead, lead.id == Suggestion.merged_into)
            .where(Suggestion.duty.is_not(None), Message.sent_at >= since, routing.message_scope(set(my_sides))))
        for ch, gid, sent_at, status, send_status, duty, sides_done, lead_id, lead_status, lead_duty, lead_sides in rows:
            sug = SimpleNamespace(status=status, send_status=send_status, duty=duty, sides_done=sides_done)
            parent = (SimpleNamespace(status=lead_status, duty=lead_duty, sides_done=lead_sides)
                      if lead_id is not None else None)
            split_by_group.setdefault((ch, gid), []).append((sent_at, sug, parent))
    for key, g in groups.items():
        g.single = single_info.get(key)
        g.owner = _brief(owners.get(key))
        codes = products.normalize(manual_products.get(key)) or products.by_name(g.group_name)
        g.mixed = knowledge_owners.is_mixed(codes)
        g.line_owners = {line: _brief(line_owners.get((*key, line))) for line in knowledge_owners.LINES}
        conv = open_convs.get(key)
        g.conversation_open = conv is not None
        g.handlers = _handler_outputs(session, conv, team_names, sides, viewer=staff, owner_rows=owner_rows)
        side = my_sides.get(key)
        if side:
            for sent_at, sug, parent in split_by_group.get(key, []):
                if _aware(sent_at) < _aware(conv.opened_at) - timedelta(seconds=2):
                    continue
                effective = parent if sug.status == S.MERGED and parent else sug
                counted = (sug.status in TODO or sug.send_status in send_queue.NEEDS_ACTION or
                           (sug.status == S.MERGED and parent is not None and parent.status in TODO))
                if effective.duty in ("support", "ops") and effective.duty != side and counted:
                    g.pending_count -= 1
                elif effective.duty == "both":
                    done = any(item.get("side") == side for item in (effective.sides_done or []))
                    if done and counted:
                        g.pending_count -= 1
                    elif not done and not counted and effective.status in (S.ADOPTED, S.EDITED, S.DISMISSED, S.ANSWERED):
                        g.pending_count += 1
        g.started_by = conv.started_by if conv else None
        if conv is None and key in ended:
            g.ended_at, g.ended_by = ended[key].ended_at, ended[key].ended_by
    result = list(groups.values())
    _fill_names(session, result)
    if q:
        result = [g for g in result if q.lower() in (g.group_name or g.group_id).lower()
                  or (not g.group_name and q in f"未命名的群 · {g.group_id[-4:]}")]
    if view == "todo":
        admin = staff.role == Role.ADMIN

        def todo(g: GroupOut) -> bool:
            if g.conversation_open and any(h.id == staff.id for h in g.handlers):
                return True
            # 别人正在处理的群不算我的待处理；没有会话却还有待处理消息的（早期遗留）照样算
            return bool(g.pending_count) and (admin or not g.conversation_open)

        result = sorted((g for g in result if todo(g)), key=lambda g: g.pending_count == 0)
        incoming = {(c, gid): (token, at) for c, gid, token, at in session.execute(_transfers(staff.id))}
        if incoming:
            for g in result:
                if transfer := incoming.get((g.channel, g.group_id)):
                    g.unread_transfer = transfer[0]
            result.sort(key=lambda g: (g.unread_transfer is None,
                        -_aware(incoming[g.channel, g.group_id][1]).timestamp() if g.unread_transfer else 0))
    elif view == "unassigned":
        result = [g for g in result if g.conversation_open and not g.handlers]
    return result[offset:offset + limit]


def _add_fresh_singles(session: Session, groups: dict) -> None:
    """发起会话选了还没聊过的企业微信好友、第一句还没发出去（或还没从会话存档拉回来）：聊天记录是空的，
    也要在群列表里，不然发起的人找不到它。"""
    from app.channels.wecom import friends, single
    rows = session.execute(select(Conversation.group_id, Conversation.opened_at).where(
        Conversation.ended_at.is_(None), Conversation.channel == Channel.WECOM,
        Conversation.group_id.startswith(single.PREFIX, autoescape=True)))
    added = False
    for group_id, opened_at in rows:
        key = (Channel.WECOM, group_id)
        if key in groups:
            continue
        row = friends.friend(session, group_id)
        groups[key] = GroupOut(channel=Channel.WECOM, group_id=group_id, group_name=row.name if row else None,
                               is_external_group=True, last_message_at=opened_at, last_content="还没聊过，发出第一句吧",
                               message_count=0, pending_count=0)
        added = True
    if added:  # 按发起的时间排进列表（和别的群一样最近的在前）
        ordered = sorted(groups.items(), key=lambda kv: kv[1].last_message_at, reverse=True)
        groups.clear()
        groups.update(ordered)


def _drop_unreachable(session: Session, groups: dict, open_convs: dict[tuple, Conversation]) -> dict:
    """企业微信群里接入工作台的发送号（数帆小易、平台-小数等）一个都不在的：工作台回不了，不显示（12-08 用户定）。
    还有人在处理的先留着，等他结束（来消息时、上线时会自动结束，一般不会有）。"""
    hidden = reach.unreachable_keys(session, {k: g.last_message_at for k, g in groups.items()})
    if not hidden:
        return groups
    return {k: g for k, g in groups.items() if k not in hidden or routing.handlers(open_convs.get(k))}


def _open_and_ended(session: Session) -> tuple[dict[tuple, Conversation], dict[tuple, object]]:
    """每个群进行中的会话；没有进行中会话的群，最近一次是谁、什么时候结束的（免得以为结束不了）。

    结束的只取这两列：整行查出来会连带把处理人、处理人的组和登录账号都查一遍（群列表每次多花几十毫秒）。
    """
    open_convs = {(c.channel, c.group_id): c for c in session.scalars(
        select(Conversation).where(Conversation.ended_at.is_(None)))}
    last_end = (select(Conversation.channel, Conversation.group_id, func.max(Conversation.ended_at).label("at"))
                .where(Conversation.ended_at.is_not(None)).group_by(Conversation.channel, Conversation.group_id)
                .subquery())
    ended = {(r.channel, r.group_id): r for r in session.execute(
        select(Conversation.channel, Conversation.group_id, Conversation.ended_at, Conversation.ended_by).join(
            last_end, and_(Conversation.channel == last_end.c.channel, Conversation.group_id == last_end.c.group_id,
                           Conversation.ended_at == last_end.c.at)))}
    return open_convs, ended


def _fill_names(session: Session, groups: list) -> None:
    """最新一条消息可能没带群名（如群名查询失败），用历史上的群名补上。"""
    for g in groups:
        if g.group_name:
            continue
        g.group_name = session.scalar(
            select(Message.group_name)
            .where(Message.channel == g.channel, Message.group_id == g.group_id, Message.group_name.is_not(None))
            .order_by(Message.sent_at.desc()).limit(1)
        )


@router.get("/groups/directory", response_model=list[DirectoryGroupOut])
def group_directory(
    q: str | None = Query(None, max_length=100, description="按群名、好友的备注/微信名/公司搜索"),
    kind: Literal["all", "group", "friend"] = Query("all", description="group 只要工作台里有聊天记录的；friend 只要还没聊过的微信好友"),
    limit: int = Query(500, ge=1, le=1000),
    session: Session = Depends(get_session),
) -> list[DirectoryGroupOut]:
    """发起会话时选群：工作台收到过消息的所有群（不只分给自己的），最近有消息的在前，
    带负责人、谁在处理、最近一次什么时候结束；后面是发送号里还没在工作台聊过的企业微信好友，最近加的在前。
    只有群名等概况，不含聊天内容。"""
    from app.channels.wecom import single
    last = (select(Message.channel, Message.group_id, func.max(Message.sent_at).label("last_at"))
            .group_by(Message.channel, Message.group_id).subquery())
    rows = session.execute(
        select(Message.channel, Message.group_id, Message.group_name, Message.is_external_group, last.c.last_at)
        .join(last, and_(Message.channel == last.c.channel, Message.group_id == last.c.group_id,
                         Message.sent_at == last.c.last_at))
        .order_by(last.c.last_at.desc(), Message.id)
    )
    groups: dict[tuple, DirectoryGroupOut] = {}
    for channel, group_id, name, external, last_at in rows:
        groups.setdefault((channel, group_id), DirectoryGroupOut(
            channel=channel, group_id=group_id, group_name=name, is_external_group=external, last_message_at=last_at))
    chatted = {g for c, g in groups if c == Channel.WECOM and single.is_single(g)}
    open_convs, ended = _open_and_ended(session)
    groups = _drop_unreachable(session, groups, open_convs)  # 接入的号都不在的群发不了，不给选
    result = list(groups.values()) if kind != "friend" else []
    _fill_names(session, result)
    whose = _single_customers(session, [g.group_id for g in result if g.channel == Channel.WECOM
                                        and single.is_single(g.group_id)])
    if q:  # 单聊也能按对上的客户、客户所在的群搜
        result = [g for g in result if q.lower() in (g.group_name or g.group_id).lower()
                  or any(q.lower() in w.lower() for w in whose.get(g.group_id, ((), (), ()))[2])]
    result = result[:limit]
    for g in result:
        if g.group_id in whose:
            g.customer, g.customer_candidates, _ = whose[g.group_id]
    single_info = single.outputs(session, [(g.channel, g.group_id) for g in result])
    if kind != "group" and len(result) < limit:
        result += _friend_rows(session, q or "", chatted, limit - len(result))
    owners = {(o.channel, o.group_id): o.owner for o in session.scalars(select(GroupOwner))}
    team_names = dict(session.execute(select(Team.id, Team.name)).all())
    sides = routing.team_sides(session)
    for g in result:
        key = (g.channel, g.group_id)
        g.single = single_info.get(key) or g.single
        g.owner = _brief(owners.get(key))
        conv = open_convs.get(key)
        g.conversation_open = conv is not None
        g.handlers = _handler_outputs(session, conv, team_names, sides)
        if conv is None and key in ended:
            g.ended_at, g.ended_by = ended[key].ended_at, ended[key].ended_by
    return result


def _group_names(row) -> list[str]:
    return [g.get("name") or "未命名群" for g in (row.groups if row else None) or [] if isinstance(g, dict)]


def _single_customers(session: Session, group_ids: list[str]) -> dict[str, tuple]:
    """聊过的单聊：group_id → (对上的客户, 候选客户, 搜索用的词：客户、候选、好友所在的群)。"""
    from app.channels.wecom import single
    if not group_ids:
        return {}
    links = {link.group_id: link for link in session.scalars(select(CustomerGroupLink).where(
        CustomerGroupLink.channel == Channel.WECOM, CustomerGroupLink.group_id.in_(group_ids)))}
    pairs = {gid: single.parse(gid) for gid in group_ids}
    friend_rows = {(f.account_id, f.external_userid): f for f in session.scalars(select(WecomFriend).where(
        WecomFriend.external_userid.in_({ids[1] for ids in pairs.values() if ids})))}
    result = {}
    for gid, ids in pairs.items():
        link, friend = links.get(gid), friend_rows.get(ids) if ids else None
        customer = link.customer if link else None
        candidates = list(link.candidates or []) if link and not customer else []
        result[gid] = (customer, candidates, [w for w in (customer, *candidates, *_group_names(friend)) if w])
    return result


def _friend_rows(session: Session, q: str, chatted: set[str], limit: int) -> list[DirectoryGroupOut]:
    """发送号里还没在工作台聊过的企业微信好友。搜名字一个都没搜到时现查一次企业微信（可能是刚加的）。"""
    from app.channels.wecom import friends, single
    rows = friends.choices(session, q, chatted)
    if not rows and q.strip() and friends.maybe_resync(session):
        rows = friends.choices(session, q, chatted)
    rows = rows[:limit]
    names = friends.accounts(session)
    clashes = friends.name_clashes(session) if rows else set()
    return [DirectoryGroupOut(
        channel=Channel.WECOM, group_id=single.make_id(r.account_id, r.external_userid), group_name=r.name,
        is_external_group=True, friend_since=r.added_at, name_clash=(r.account_id, r.name) in clashes,
        customer=r.customer, customer_candidates=r.customer_candidates or [], friend_groups=_group_names(r),
        single=SingleChatOut(account_id=r.account_id, account_name=names.get(r.account_id, r.account_id),
                             contact_name=r.name, corp_name=r.corp_name,
                             contact_type="wecom" if r.type == 2 else "wechat"),
    ) for r in rows]


@router.post("/conversations/invite", response_model=StaffBrief)
def invite_conversation(body: InviteIn, staff: Staff = Depends(current_staff),
                        session: Session = Depends(get_session)) -> Staff:
    target = routing.invite(session, staff, body.channel, body.group_id, team_id=body.team_id, side=body.side,
                            target_id=body.staff_id)
    session.commit()
    return target


@router.post("/conversations/assist", response_model=StaffBrief)
def assist_conversation(body: AssistIn, staff: Staff = Depends(current_staff),
                        session: Session = Depends(get_session)) -> Staff:
    """点名请一位同事协助：自己照常处理，对方进来一起看、能帮着回，不占哪个组的那一份。"""
    target = routing.assist(session, staff, body.channel, body.group_id, body.staff_id)
    session.commit()
    return target


@router.post("/conversations/start", response_model=ConversationStartOut, status_code=status.HTTP_201_CREATED)
def start_conversation(body: EndIn, staff: Staff = Depends(current_staff),
                       session: Session = Depends(get_session)) -> Conversation:
    """主动发起会话：群里没有进行中的会话就开一个归自己；有、但还没分给人的，接过来。

    别的组已经在处理，自己这边还缺人时直接加入。自己这边有人处理时返回 409。
    发送号的企业微信好友还没在工作台聊过的也能发起：先开一个空会话，第一句发出去以后和别的单聊一样。
    """
    from app.channels.wecom import friends, single
    if not friends.known(session, body.channel, body.group_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "没有这个群的消息")
    fresh = body.channel == Channel.WECOM and single.is_single(body.group_id) and not session.scalar(
        select(Message.id).where(Message.channel == body.channel, Message.group_id == body.group_id).limit(1))
    try:
        conv = routing.start(session, staff, body.channel, body.group_id)
    except routing.Busy as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    if fresh:
        # 还没聊过的好友：先查好联系人资料、对上客户、按任务表补负责人，客户档案卡打开就有
        try:
            single.prepare(session, body.group_id)
        except Exception:  # noqa: BLE001  查不到资料不影响发起，第一句消息进来时还会再查
            session.rollback()
            log.warning("发起单聊时查联系人资料失败", exc_info=True)
        session.refresh(conv)
    return conv


@router.post("/conversations/take-over", response_model=TakeOverResult)
def take_over(body: EndIn, staff: Staff = Depends(current_staff), session: Session = Depends(get_session)) -> TakeOverResult:
    """「我来接」：任何技术支持都能把别人手上进行中的会话直接接过来（用户 12-07 定），不用等对方转。

    原来处理的人收到提醒（新消息提醒里「某某 接走了这个会话」），聊天记录里留一条分隔线。没有进行中的会话返回 409。
    """
    from app.channels.wecom import friends
    if not friends.known(session, body.channel, body.group_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "没有这个群的消息")
    try:
        previous = routing.take_over(session, staff, body.channel, body.group_id)
    except routing.NoConversation as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    return TakeOverResult(previous=_brief(previous))


@router.put("/groups/owner", status_code=status.HTTP_204_NO_CONTENT)
def set_owner(body: OwnerIn, staff: Staff = Depends(require_admin), session: Session = Depends(get_session)) -> None:
    """指定或取消群负责人（管理员）。群里有进行中、还没分给人的会话时，按新负责人重新分配。"""
    from app.channels.wecom import friends
    if not friends.known(session, body.channel, body.group_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "没有这个群的消息")
    row = session.get(GroupOwner, (body.channel, body.group_id))
    if body.owner_id is None:
        if row:
            session.delete(row)
    else:
        owner = session.get(Staff, body.owner_id)
        if owner is None or not owner.active:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "成员不存在或已停用")
        not_developer(owner)
        if row is None:
            row = GroupOwner(channel=body.channel, group_id=body.group_id, owner_id=owner.id)
            session.add(row)
        row.owner_id, row.updated_by = owner.id, staff.name
    session.flush()
    session.expire_all()
    conv = routing.current(session, body.channel, body.group_id, lock=True)
    if conv is not None and not routing.handlers(conv):
        routing.assign_new(session, conv)
    session.commit()


@router.put("/groups/line-owner", status_code=status.HTTP_204_NO_CONTENT)
def set_line_owner(body: LineOwnerIn, staff: Staff = Depends(require_admin),
                   session: Session = Depends(get_session)) -> None:
    """混合群按产品线指定负责人（管理员）：BI（有数、知数）/ 中台。知识库按它分给人审核；不设的用群负责人。"""
    exists = session.scalar(
        select(Message.id).where(Message.channel == body.channel, Message.group_id == body.group_id).limit(1))
    if exists is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "没有这个群的消息")
    row = session.get(GroupLineOwner, (body.channel, body.group_id, body.line))
    if body.owner_id is None:
        if row:
            session.delete(row)
    else:
        owner = session.get(Staff, body.owner_id)
        if owner is None or not owner.active:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "成员不存在或已停用")
        not_developer(owner)
        if row is None:
            row = GroupLineOwner(channel=body.channel, group_id=body.group_id, line=body.line, owner_id=owner.id)
            session.add(row)
        row.owner_id, row.updated_by = owner.id, staff.name
    session.commit()


@router.post("/conversations/assign", response_model=StaffBrief)
def reassign(body: AssignIn, staff: Staff = Depends(current_staff), session: Session = Depends(get_session)) -> Staff:
    """把进行中的会话转给同事（管理员、群负责人、正在处理的人可以转）。"""
    conv = routing.current(session, body.channel, body.group_id, lock=True)
    if conv is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "这个群现在没有进行中的会话")
    if not routing.can_reassign(session, staff, body.channel, body.group_id, conv):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有管理员、群负责人和正在处理的人能转给别人")
    target = session.get(Staff, body.staff_id)
    if target is None or not target.active:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "成员不存在或已停用")
    not_developer(target)
    people = routing.handlers(conv)
    if target.id in people:
        raise HTTPException(status.HTTP_409_CONFLICT, f"{target.name} 已经在处理这个会话了")
    previous = body.from_staff_id
    if previous is None:
        if staff.role != Role.ADMIN and staff.id in people:
            previous = staff.id
        elif len(people) == 1:
            previous = next(iter(people))
        elif people:
            row = routing.matching_handler(session, conv, target.team_id)
            if row is None:
                raise HTTPException(status.HTTP_409_CONFLICT, "这个会话有好几个人在处理，请选转走谁的那一份")
            previous = row.staff_id
    helping = previous is not None and bool(getattr(routing.handler_for(conv, previous), "assist", False))
    before = session.get(Staff, previous) if previous is not None else None
    if previous is None:
        row = routing.add_handler(session, conv, target, target.team_id)
    else:
        row = routing.replace_handler(session, conv, previous, target)
    # 记下谁转给谁（12-18 泡泡 #74 魏璐璐：会话被转回来，看不出是谁转的）
    transfer_id = uuid.uuid4()
    session.add(ConversationJoin(id=transfer_id, conversation_id=conv.id, channel=conv.channel, group_id=conv.group_id,
                                 staff_id=target.id, staff_name=target.name, by_id=staff.id, by_name=staff.name,
                                 kind="transfer", side="team", from_name=before.name if before else None,
                                 at=row.assigned_at))
    if previous is not None and target.id != staff.id and not helping:  # 协助的人换人帮忙不算求助
        # 转交已持有当前会话锁。直接更新未读主键，旧回执先删掉旧行时按首次转入新增。
        changed = session.execute(update(TransferUnread).where(
            TransferUnread.staff_id == target.id, TransferUnread.conversation_id == conv.id,
        ).values(transfer_id=transfer_id, assigned_at=row.assigned_at)).rowcount
        if changed == 0:
            session.add(TransferUnread(staff_id=target.id, conversation_id=conv.id,
                                       transfer_id=transfer_id, assigned_at=row.assigned_at))
        # 转给同事求助：还没回复的几轮记为 AI 没答上（分给还没人处理的会话、自己接手的不算）
        for sug in session.scalars(
            select(Suggestion).join(Message, Message.id == Suggestion.message_id)
            .where(Message.channel == body.channel, Message.group_id == body.group_id,
                   Suggestion.status.in_([S.READY, S.FAILED]))
        ):
            reflow.mark_missed(sug, "transfer", staff.name)
    session.commit()
    return target


@router.put("/groups/name", response_model=GroupNameOut)
def set_group_name(body: GroupNameIn, staff: Staff = Depends(current_staff),
                   session: Session = Depends(get_session)) -> GroupNameOut:
    """手动填写群名（渠道接口查不到群名时用）。已入库的消息一并改成这个名字，之后进来的消息查不到群名时也用它。"""
    routing.ensure_access(session, staff, body.channel, body.group_id)
    exists = session.scalar(
        select(Message.id).where(Message.channel == body.channel, Message.group_id == body.group_id).limit(1)
    )
    if exists is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "没有这个群的消息")
    row = session.get(GroupName, (body.channel, body.group_id))
    if row is None:
        row = GroupName(channel=body.channel, group_id=body.group_id, name=body.name)
        session.add(row)
    row.name, row.updated_by = body.name, staff.name
    session.execute(
        update(Message).where(Message.channel == body.channel, Message.group_id == body.group_id)
        .values(group_name=body.name)
    )
    session.commit()
    # 同名的群自动发送会拒绝（怕发错群），提前提醒
    same = session.scalar(
        select(func.count(distinct(Message.group_id))).where(
            Message.channel == body.channel, Message.group_name == body.name, Message.group_id != body.group_id
        )
    )
    return GroupNameOut(channel=body.channel, group_id=body.group_id, name=body.name, duplicate=bool(same) if body.channel == Channel.WECOM else False)


def _page(session: Session, base, direction: Literal["before", "after"], pivot: Message | None, limit: int):
    stmt = base
    if pivot is not None:
        if direction == "before":
            stmt = stmt.where(or_(Message.sent_at < pivot.sent_at,
                                  and_(Message.sent_at == pivot.sent_at, Message.id < pivot.id)))
        else:
            stmt = stmt.where(or_(Message.sent_at > pivot.sent_at,
                                  and_(Message.sent_at == pivot.sent_at, Message.id > pivot.id)))
    if direction == "before":
        stmt = stmt.order_by(Message.sent_at.desc(), Message.id.desc())
    else:
        stmt = stmt.order_by(Message.sent_at, Message.id)
    rows = list(session.execute(stmt.limit(limit + 1)))
    more = len(rows) > limit
    rows = rows[:limit]
    if direction == "before":
        rows.reverse()
    return rows, more


def _item(m: Message, s: Suggestion | None, sent_by: str | None = None,
          sides: our_accounts.Sides | None = None) -> InboxItem:
    out = MessageOut.model_validate(m)
    if m.channel == Channel.WECOM and (m.raw or {}).get("msgtype") == "mixed":
        if m.recalled_at:
            out.record = None
        elif not m.record:
            from app.channels.wecom import chatrecord
            # 旧消息只生成展示数据，打开会话不下载、不写库。
            parsed = chatrecord.parse(m.raw)
            out.record = chatrecord.public(parsed)
            if out.record and any(i.get("fid") for i in parsed["items"]):
                out.record["on_demand"] = True
    out.sent_by = sent_by
    if sides is not None:
        our_accounts.mark(out, m, sides)
    return InboxItem(message=out, suggestion=SuggestionOut.model_validate(s) if s else None)


def _sent_here(session: Session, channel: Channel, group_id: str, messages: list[Message]) -> dict[uuid.UUID, SendTask]:
    """这一页里在工作台发出的消息各是哪次发送：发送记录对上聊天记录里的那几条（和撤回、「由 X 在工作台发出」同一套认法）。

    会话页据此把自己借别组的号发的也放右边，气泡下写「由 X 在工作台发出」；引用回复按它知道引用的是哪一条。
    """
    from app.channels import ADAPTERS

    ours = [m for m in messages if not ADAPTERS[channel].is_customer(m)]
    if not ours:
        return {}
    aware = send_queue._aware
    lo = min(aware(m.sent_at) for m in ours)
    hi = max(aware(m.sent_at) for m in ours)
    tasks = list(session.scalars(
        select(SendTask).where(SendTask.channel == channel, SendTask.group_id == group_id,
                               SendTask.status == SendStatus.SENT, SendTask.created_by.is_not(None),
                               SendTask.created_at <= hi + send_queue.LAND_BEFORE,
                               SendTask.finished_at >= lo - send_queue.LAND_AFTER - timedelta(minutes=1))))
    if not tasks:
        return {}
    wanted = {m.id for m in ours}
    out: dict[uuid.UUID, SendTask] = {}
    for task_id, match in send_queue.landed(session, tasks).items():
        task = next(t for t in tasks if t.id == task_id)
        for m in match.messages:
            if m.id in wanted:
                out[m.id] = task
    return out


def _quoted(session: Session, channel: Channel, group_id: str, messages: list[Message],
            sent: dict[uuid.UUID, SendTask]) -> dict[uuid.UUID, Message]:
    """这一页里的引用回复各引用了哪条，知道的才给；已撤回的不给。

    - 在工作台里发的（泡泡 #90 宋奔）：发送记录里记着引用的是哪条，哪个渠道都有。页面原来按时间猜，猜成了后来发的另一张图。
    - 钉钉、飞书别人发的（泡泡 #89 宋奔）：带了被引用那条的消息号，按它对上同一个群里收过的那条。
    """
    by_task = {m.id: sent[m.id].quote_message_id for m in messages
               if m.id in sent and m.msg_type == MessageType.TEXT and sent[m.id].quote_message_id}
    by_ext = {m.id: ext for m in messages if m.id not in by_task and (ext := quotes.quoted_external_id(m))}
    if not by_task and not by_ext:
        return {}
    found = list(session.scalars(select(Message).where(
        Message.channel == channel, Message.group_id == group_id, Message.recalled_at.is_(None),
        or_(Message.id.in_(set(by_task.values())), Message.external_id.in_(set(by_ext.values()))))))
    ids, exts = {q.id: q for q in found}, {q.external_id: q for q in found}
    return ({mid: ids[i] for mid, i in by_task.items() if i in ids}
            | {mid: exts[ext] for mid, ext in by_ext.items() if ext in exts})


def _items(session: Session, channel: Channel, group_id: str, rows,
           sides: our_accounts.Sides | None = None) -> list[InboxItem]:
    messages = [m for m, _ in rows]
    sent = _sent_here(session, channel, group_id, messages)
    quoted = _quoted(session, channel, group_id, messages, sent)
    out = [_item(m, s, sent[m.id].created_by if m.id in sent else None, sides) for m, s in rows]
    for item in out:
        if (q := quoted.get(item.message.id)) is not None:
            item.message.quoted_id = q.id
            item.message.quoted_attachment = AttachmentOut.model_validate(q.attachment) if q.attachment else None
    return out


@router.get("/conversation", response_model=ConversationOut)
def conversation(
    channel: Channel,
    group_id: str,
    before: uuid.UUID | None = Query(None, description="加载这条消息之前的更早消息"),
    after: uuid.UUID | None = Query(None, description="加载这条消息之后的更新消息"),
    anchor: uuid.UUID | None = Query(None, description="定位到这条消息，返回它前后的消息"),
    limit: int = Query(50, ge=1, le=200),
    older: int | None = Query(None, ge=0, le=200, description="和 anchor 一起用：取它之前的几条（默认 limit 的一半），"
                              "其余都取它之后的。页面刷新已显示的消息时传 0，免得多查一倍用不上的旧消息"),
    staff: Staff = Depends(current_staff),
    session: Session = Depends(get_session),
) -> ConversationOut:
    """一个群的聊天记录，按时间从早到晚。不传 before/after/anchor 时返回最新的 limit 条。

    outbox 是工作台发出、还没出现在聊天记录里的消息：排队、发送中、失败或取消的，以及 3 分钟内刚发出的
    （发出的消息要等会话存档拉回来才会出现在记录里）。
    """
    base = (
        select(Message, Suggestion)
        .outerjoin(Suggestion, Suggestion.message_id == Message.id)
        .where(Message.channel == channel, Message.group_id == group_id)
    )

    def pivot(message_id: uuid.UUID) -> Message:
        m = session.get(Message, message_id)
        if m is None or m.channel != channel or m.group_id != group_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "消息不存在或不属于这个群")
        return m

    routing.ensure_access(session, staff, channel, group_id)
    send_queue.expire_stale_if_due(session)
    # 看的人自己组用的号发的放右边（泡泡 #44、用户 12-18 定）
    sides = our_accounts.sides(session, staff, channel)
    outbox = _outbox(session, channel, group_id, sides)
    conv = routing.current(session, channel, group_id)
    from app.channels.wecom import single
    single_info = single.outputs(session, [(channel, group_id)]).get((channel, group_id))
    # 分工和拉人选项只看同一份缓存，不让打开群等企业微信。
    teams, pair = routing.handler_options(session, channel, group_id, network=False)
    team_names = dict(session.execute(select(Team.id, Team.name)).all())
    joins = session.scalars(select(ConversationJoin).where(ConversationJoin.channel == channel,
        ConversationJoin.group_id == group_id).order_by(ConversationJoin.at.desc()).limit(100)).all()
    transfer = session.execute(_transfers(staff.id).where(Conversation.id == conv.id)).first() if conv else None
    extra = dict(unread_transfer=transfer.transfer_id if transfer else None, duty_pair={"support": _brief(pair.support), "ops": _brief(pair.ops)} if pair else None,
                 handlers=_handler_outputs(session, conv, team_names, pair=pair, viewer=staff),
                 handler_teams=[TeamBrief.model_validate(team) for team in teams],
                 joins=[ConversationJoinOut.model_validate(j) for j in reversed(joins)], single=single_info, outbox=outbox, ends=_ends(session, channel, group_id), starts=_starts(session, channel, group_id),
                 takeovers=_takeovers(session, channel, group_id),
                 owner=_brief(routing.owner_of(session, channel, group_id)),
                 conversation_open=conv is not None,
                 started_by=conv.started_by if conv else None)

    if anchor:
        m = pivot(anchor)
        n_before = limit // 2 if older is None else min(older, limit)
        prior, more_before = _page(session, base, "before", m, n_before)
        newer, more_after = _page(session, base, "after", m, limit - n_before)
        own = session.scalar(select(Suggestion).where(Suggestion.message_id == m.id))
        items = _items(session, channel, group_id, [*prior, (m, own), *newer], sides)
        return ConversationOut(items=items, has_more_before=more_before, has_more_after=more_after, **extra)
    if after:
        rows, more = _page(session, base, "after", pivot(after), limit)
        return ConversationOut(items=_items(session, channel, group_id, rows, sides), has_more_before=True, has_more_after=more,
                               **extra)
    rows, more = _page(session, base, "before", pivot(before) if before else None, limit)
    return ConversationOut(items=_items(session, channel, group_id, rows, sides), has_more_before=more, has_more_after=bool(before),
                           **extra)


BEIJING = timezone(timedelta(hours=8))


@router.get("/conversation/search", response_model=ConversationSearchOut)
def search_conversation(
    channel: Channel,
    group_id: str,
    q: str = Query("", max_length=100, description="关键字：消息文字或文件名里有这几个字"),
    sender_id: str | None = Query(None, max_length=128, description="只看这个人说的"),
    start: date | None = Query(None, description="从这天起（北京时间，含当天）"),
    end: date | None = Query(None, description="到这天止（北京时间，含当天）"),
    limit: int = Query(50, ge=1, le=200),
    staff: Staff = Depends(current_staff),
    session: Session = Depends(get_session),
) -> ConversationSearchOut:
    """在一个群的聊天记录里查找（12-09 胡耀民提）：按关键字、谁说的、哪几天。从新到旧最多 limit 条；
    一个条件都没给时只返回群里说过话的人（给页面的下拉框用），不列消息。点查到的消息用 /conversation?anchor= 跳过去。"""
    routing.ensure_access(session, staff, channel, group_id)
    in_group = (Message.channel == channel, Message.group_id == group_id)
    last = func.max(Message.sent_at)
    senders = [
        SenderOption(sender_id=sid, name=(name or sid), count=n)
        for sid, name, n, _ in session.execute(
            select(Message.sender_id, func.max(Message.sender_name), func.count(Message.id), last)
            .where(*in_group).group_by(Message.sender_id).order_by(last.desc()).limit(300)
        )
    ]
    words = q.strip().lower()
    if not (words or sender_id or start or end):
        return ConversationSearchOut(hits=[], has_more=False, senders=senders)
    stmt = select(Message).outerjoin(Attachment, Attachment.id == Message.attachment_id).where(*in_group)
    if words:
        stmt = stmt.where(or_(func.lower(Message.content).contains(words, autoescape=True),
                              func.lower(Attachment.filename).contains(words, autoescape=True)))
    if sender_id:
        stmt = stmt.where(Message.sender_id == sender_id)
    if start:
        stmt = stmt.where(Message.sent_at >= datetime.combine(start, time(), BEIJING).astimezone(timezone.utc))
    if end:
        stmt = stmt.where(Message.sent_at < datetime.combine(end + timedelta(days=1), time(), BEIJING).astimezone(timezone.utc))
    rows = list(session.scalars(stmt.order_by(Message.sent_at.desc(), Message.id.desc()).limit(limit + 1)))
    return ConversationSearchOut(hits=[MessageOut.model_validate(m) for m in rows[:limit]], has_more=len(rows) > limit,
                                 senders=senders)


def _ends(session: Session, channel: Channel, group_id: str, limit: int = 100) -> list[ConversationEndOut]:
    # 只用到结束时间和谁结束的：不连带查处理人（每个处理人又带出组和登录账号，打开一个群多查七八次）
    rows = session.scalars(
        select(Conversation).options(lazyload(Conversation.handlers))
        .where(Conversation.channel == channel, Conversation.group_id == group_id,
               Conversation.ended_at.is_not(None))
        .order_by(Conversation.ended_at.desc()).limit(limit)
    ).all()
    return [ConversationEndOut.model_validate(e) for e in reversed(rows)]


def _starts(session: Session, channel: Channel, group_id: str, limit: int = 100) -> list[ConversationStartOut]:
    rows = session.scalars(
        select(Conversation).options(lazyload(Conversation.handlers))
        .where(Conversation.channel == channel, Conversation.group_id == group_id,
               Conversation.started_by.is_not(None))
        .order_by(Conversation.opened_at.desc()).limit(limit)
    ).all()
    return [ConversationStartOut.model_validate(c) for c in reversed(rows)]


def _takeovers(session: Session, channel: Channel, group_id: str, limit: int = 100) -> list[TakeoverOut]:
    rows = session.scalars(
        select(ConversationTakeover).where(ConversationTakeover.channel == channel, ConversationTakeover.group_id == group_id)
        .order_by(ConversationTakeover.at.desc()).limit(limit)
    ).all()
    return [TakeoverOut.model_validate(t) for t in reversed(rows)]


def _outbox(session: Session, channel: Channel, group_id: str,
            sides: our_accounts.Sides | None = None) -> list[SendTaskOut]:
    """工作台发出的消息。已发出的：刚发出 3 分钟内的、撤回中或 10 分钟内撤回过的，
    以及撤回时限内已在聊天记录里认出来的（页面上显示在那条消息下面，不再单独显示一份）。"""
    now = datetime.now(timezone.utc)
    recent = now - timedelta(minutes=3)
    tasks = list(session.scalars(
        select(SendTask)
        .where(SendTask.channel == channel, SendTask.group_id == group_id, SendTask.replaced_by.is_(None),
               or_(SendTask.status.in_(send_queue.PENDING),
                   and_(SendTask.status == SendStatus.SENT,
                        SendTask.finished_at >= now - send_queue.RECALL_WINDOW - timedelta(minutes=10)),
                   and_(SendTask.status == SendStatus.SENT, SendTask.recall_status.in_(send_queue.RECALL_ACTIVE))))
        .order_by(SendTask.created_at)
    ))
    # 未核实的企微文件保留在现有发件箱窗口内，不能过 3 分钟就消失。
    landed = send_queue.landed(session, [t for t in tasks if t.status == SendStatus.SENT],
                               include_pending_files=True)

    def keep(t: SendTask) -> bool:
        if t.status != SendStatus.SENT:
            return True
        aware = send_queue._aware
        return (t.id in landed or t.recall_status in send_queue.RECALL_ACTIVE
                or (t.finished_at is not None and aware(t.finished_at) >= recent)
                or (t.recall_finished_at is not None and aware(t.recall_finished_at) >= now - timedelta(minutes=10)))
    kept = [t for t in tasks if keep(t)]
    # 显示「由哪台发送电脑发」要用的发送程序一次取齐并留着：会话不替没人引用的对象占着，
    # 不留着的话下面每条都要重查一遍发送程序和它的持有人（12-17 一个群 7 条就多查 28 次）
    ids = {t.agent_id or t.assigned_agent for t in kept} - {None}
    agents = list(session.scalars(select(SendAgent).where(SendAgent.agent_id.in_(ids)))) if ids else []
    out = [task_out(session, t, landed.get(t.id)) for t in kept]
    del agents
    if sides is not None:
        for task, item in zip(kept, out):
            item.own_account = our_accounts.task_own(task, sides)
    return out


@router.get("/conversation/members", response_model=list[MemberOut])
def group_members(channel: Channel, group_id: str, staff: Staff = Depends(current_staff),
                  session: Session = Depends(get_session)) -> list[MemberOut]:
    """群里能 @ 的人（输入框打 @ 时选）。最近说过话的排在前面。
    企业微信群里我方别的组用的号（如中台技术支持看平台-小数、小易）也列出来，标「我方·组名」（泡泡 #75 曹俊）；
    自己组用来发消息的那个号不列（号 @ 不了自己）。"""
    routing.ensure_access(session, staff, channel, group_id)
    accounts = None
    if channel == Channel.WECOM:
        s = our_accounts.sides(session, staff, channel)
        accounts = {a.account_id: s.team_names.get(a.team_id, "") for a in session.scalars(
            select(SendAgent).where(SendAgent.account_id.is_not(None))) if not s.own(a.team_id)}
    return mentions.group_members(session, channel, group_id, accounts=accounts)


@router.post("/conversations/send", response_model=SendTaskOut, status_code=status.HTTP_201_CREATED)
def send(body: SendIn, staff: Staff = Depends(current_staff), session: Session = Depends(get_session)) -> SendTaskOut:
    """在会话里发消息（文字、图片、文件），由电脑端发送程序自动发到群里。

    带 suggestion_id 时表示回复那条客户消息：该建议记为已采纳（内容和 AI 建议不同时记为修改后采纳）。
    群里没有进行中的会话时，发出就是主动发起一次会话，归发消息的人（发不出去就不算）。
    撞上数据库死锁时整个回滚、还没建发送任务，重来一次，不让同事看到报错再点一次。
    """
    if body.retry and (task := _already_taken(session, body, staff)) is not None:
        return task_out(session, task)
    task = rowlock.retry_on_deadlock(session, _send, body, staff, session, what="点发送")
    send_queue.kick(task)
    return task_out(session, task)


def _already_taken(session: Session, body: SendIn, staff: Staff) -> SendTask | None:
    """页面自动重发时（上一次点发送碰上后台换版重启，没收到回执），上一次是不是其实已经收下了：
    同一个人、同一个群、两分钟内、文字和附件都一样的就是它，不再建第二条（12-18 17:32 换版时点发送报「后台连不上」）。"""
    from app.schemas import strip_controls

    content = strip_controls(mentions.clean(body.content))
    attachments = [str(a) for a in body.attachment_ids] or None
    since = datetime.now(timezone.utc) - timedelta(minutes=2)
    for task in session.scalars(select(SendTask).where(
            SendTask.channel == body.channel, SendTask.group_id == body.group_id, SendTask.created_by == staff.name,
            SendTask.created_at >= since).order_by(SendTask.created_at.desc())):
        if task.content == content and (task.attachment_ids or None) == attachments:
            return task
    return None


def _send(body: SendIn, staff: Staff, session: Session) -> SendTask:
    """建发送任务并提交（真正发到群里在提交之后）。"""
    routing.ensure_access(session, staff, body.channel, body.group_id)
    content = mentions.clean(body.content)
    if not content and not body.attachment_ids:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "没有要发送的内容")
    found = set(session.scalars(select(Attachment.id).where(Attachment.id.in_(body.attachment_ids))))
    if missing := [a for a in body.attachment_ids if a not in found]:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"附件不存在：{missing[0]}")
    try:
        at = mentions.check(body.channel, content, body.mentions)
        quote = quotes.check(session, body.channel, body.group_id, body.quote_message_id, content)
    except (mentions.MentionError, quotes.QuoteError) as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    # 填建议时自动加上的「@客户」不算改动
    plain = mentions.without_mentions(content, [m.name for m in body.mentions])
    sug = None
    if body.suggestion_id:
        sug = session.get(Suggestion, body.suggestion_id, with_for_update=True)
        msg = session.get(Message, sug.message_id) if sug else None
        if msg is None or msg.channel != body.channel or msg.group_id != body.group_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "回复的消息不存在或不属于这个群")
    elif kind_of(plain) == "answer":
        sug = followup.latest(session, body.channel, body.group_id)
    if sug is not None:
        record_reply(session, sug, staff, content, plain, body.via_chat)
    try:
        task = send_queue.enqueue(session, body.channel, body.group_id, content, body.attachment_ids,
                                  staff.name, sug, at, staff=staff, agent_id=body.agent_id, quote=quote)
    except send_queue.SendRejected as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, send_queue.rejection_detail(exc)) from exc
    try:
        routing.start(session, staff, body.channel, body.group_id)  # 发得出去才算发起，或加入自己这边还缺人的会话
    except routing.Busy:
        pass  # 自己这边已经有人在处理（管理员、群负责人帮着回一句）：消息照发，处理人不变
    session.commit()
    return task


@router.post("/conversations/end", response_model=ConversationEndOut, status_code=status.HTTP_201_CREATED)
def end_conversation(body: EndIn, staff: Staff = Depends(current_staff),
                     session: Session = Depends(get_session)) -> Conversation | ConversationEndOut:
    """结束会话。

    群里还没回复的客户消息（AI 建议待处理、生成中、生成失败）随会话结束，不再算待处理；
    没发出去的回复（发送失败、已取消）不再发送。正在排队或发送中的回复照常发出。
    之后客户再发消息，这个群重新回到待处理，算新的一次会话。
    """
    routing.ensure_access(session, staff, body.channel, body.group_id)
    send_queue.expire_stale(session)
    now = datetime.now(timezone.utc)
    # 行锁：和发送、标无需回复等同时操作同一条消息时，后到的一方会看到最新状态（按主键锁，见 rowlock）
    open_sugs = rowlock.lock_rows(session, Suggestion, select(Suggestion.id).join(Message, Message.id == Suggestion.message_id)
                                  .where(Message.channel == body.channel, Message.group_id == body.group_id,
                                         Suggestion.status.in_(OPEN)))
    unsent = rowlock.lock_rows(session, SendTask, select(SendTask.id).where(
        SendTask.channel == body.channel, SendTask.group_id == body.group_id, SendTask.replaced_by.is_(None),
        SendTask.status.in_(send_queue.NEEDS_ACTION)))
    conv = routing.current(session, body.channel, body.group_id, lock=True)
    if conv is None and not open_sugs and not unsent:
        raise HTTPException(status.HTTP_409_CONFLICT, "这个群现在没有进行中的会话")
    leaving = routing.handler_for(conv, staff.id)
    slot = routing.slot_team(session, leaving) if leaving else None
    assisting = bool(leaving and leaving.assist)
    if conv is not None and routing.leave(session, conv, staff):
        # 记下谁结束了自己那一份（12-18 泡泡 #80 王博：中台组那份被结束了，从待处理里消失，查不到是谁、几点点的）
        session.add(ConversationJoin(conversation_id=conv.id, channel=conv.channel, group_id=conv.group_id,
                                     staff_id=staff.id, staff_name=staff.name, by_id=staff.id, by_name=staff.name,
                                     kind="leave", side="team", team_name=_team_name(session, slot),
                                     reason="assist" if assisting else None, at=now))
        # 只结束自己这一份，群里的待回复消息留给其他同事。
        for sug in session.scalars(select(Suggestion).join(Message, Message.id == Suggestion.message_id).where(
                Message.channel == body.channel, Message.group_id == body.group_id,
                Message.sent_at >= conv.opened_at, Suggestion.duty == "both")):
            duty.mark_side(session, sug, staff, "end", row=leaving)
        names = "、".join(r.staff.name for r in routing.handler_rows(conv))
        session.commit()
        return ConversationEndOut(id=conv.id, ended_by=None, ended_at=None, handed_to=names)
    for sug in open_sugs:
        sug.status, sug.handled_by, sug.handled_at = S.CLOSED, staff.name, now
    for task in unsent:
        send_queue.dismiss_task(session, task)
    if conv is None:  # 分流上线前就在待处理里的群，没有会话记录，补一条
        conv = Conversation(channel=body.channel, group_id=body.group_id, opened_at=now)
        session.add(conv)
    conv.ended_at, conv.ended_by, conv.closed_count = now, staff.name, len(open_sugs)
    session.commit()
    return conv


@router.post("/messages/{message_id}/fetch-media", response_model=MessageOut)
def fetch_media(message_id: uuid.UUID, staff: Staff = Depends(current_staff),
                session: Session = Depends(get_session)) -> Message:
    """重新下载客户发的图片或文件（之前下载失败时）。"""
    msg = session.get(Message, message_id)
    if msg is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "消息不存在")
    routing.ensure_access(session, staff, msg.channel, msg.group_id)
    if msg.channel == Channel.FEISHU:
        from app.channels.feishu import media
    elif msg.channel == Channel.DINGTALK:
        from app.channels.dingtalk import media
    elif msg.channel == Channel.POPO:
        from app.channels.popo import media
    else:
        from app.channels.wecom import media
    if msg.channel not in (Channel.WECOM, Channel.FEISHU, Channel.DINGTALK, Channel.POPO) or not (media.media_info(msg) if msg.channel == Channel.POPO else media.wants_media(msg)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "这条消息没有可下载的图片或文件")
    if msg.channel == Channel.WECOM and (msg.raw or {}).get("msgtype") == "mixed":
        session.rollback()
        media.fetch(message_id)
        fresh = session.get(Message, message_id, populate_existing=True)
        if fresh is None or fresh.recalled_at:
            raise HTTPException(409, "消息已撤回或不可用")
        routing.ensure_access(session, staff, fresh.channel, fresh.group_id)
        return fresh
    media.fetch(msg.id)
    session.expire_all()
    return session.get(Message, message_id)
