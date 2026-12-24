"""自动发送：工作台查看发送程序状态、重发/取消/改为手动；电脑端发送程序的心跳、领取任务、回报结果。"""

import asyncio
import base64
import binascii
import hmac
import re
import time
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app import auth, mentions, quotes, routing, send_queue, wecom_scan
from app.auth import current_staff
from app.config import settings
from app.db import get_session
from app.models import (Attachment, Channel, GroupSendAgent, Message, MessageType, Role, SendAgent, SendMembership,
                        SendStatus, SendTask, Staff, Suggestion, Team)
from app.schemas import (
    AgentClaimIn,
    AgentClaimOut,
    AgentQuote,
    AgentHeartbeatIn,
    AgentOut, AgentPatch, RouteIn, ResendIn, EditSentIn,
    AgentRecall,
    AgentRecallResultIn,
    AgentResultIn,
    AgentScanIn,
    AgentScanOut,
    AgentTask,
    AttachmentOut,
    MentionIn,
    QuoteOut,
    ScanClickIn,
    SendStatusOut,
    SendTaskOut,
    SuggestionOut,
)

router = APIRouter(prefix="/api", dependencies=[Depends(current_staff)])


# ---------- 工作台 ----------


@router.get("/send/status", response_model=SendStatusOut)
def send_status(session: Session = Depends(get_session)) -> SendStatusOut:
    from app.channels.feishu import listener
    state = listener.status()
    allowed = [x.strip() for x in settings.feishu_send_allow_chats.split(',') if x.strip()]
    feishu = dict(enabled=state['enabled'], connected=state['connected'], bot_name=state['bot_names'],
                  ready=state['ready'], detail=state['detail'], last_event_at=state['last_event_at'],
                  allow_chats=allowed or None, mode=state['mode'], mode_note=state['mode_note'])
    from app.channels.dingtalk import listener as ding_listener
    ding = ding_listener.status()
    ding["allow_chats"] = [x.strip() for x in settings.dingtalk_send_allow_chats.split(",") if x.strip()] or None
    ding["receive_chats"] = [x.strip() for x in settings.dingtalk_receive_chats.split(",") if x.strip()] or None
    from app.channels.popo import status as popo_status
    known = send_queue.known_agents(session) if send_queue.enabled() else send_queue.online_agents(session)
    agents = [a for a in known if send_queue.is_online(a)]
    return SendStatusOut(popo=popo_status.state(session), dingtalk=ding if ding["enabled"] else None, feishu=feishu if state["enabled"] else None,
        enabled=send_queue.enabled(),
        ready=send_queue.enabled() and any(a.wecom_ready for a in agents),
        agents=[agent_out(session, a) for a in agents],
        offline=[send_queue.label(a) for a in known if a not in agents],
    )



def agent_out(session: Session, agent: SendAgent) -> AgentOut:
    team = session.get(Team, agent.team_id) if agent.team_id else None
    return AgentOut(agent_id=agent.agent_id, last_seen=agent.last_seen, wecom_ready=agent.wecom_ready,
                    detail=agent.detail, version=agent.version, account_id=agent.account_id,
                    account_name=agent.account_name, account_source=agent.account_source, team_id=agent.team_id,
                    team_name=team.name if team else None, takes_groups=bool(agent.takes_groups),
                    label=send_queue.label(agent),
                    online=send_queue.is_online(agent), ready=send_queue.is_ready(agent), created_at=agent.created_at,
                    scan=_scan_out(agent), can_scan=wecom_scan.FEATURE in (agent.features or []),
                    holder_id=agent.holder_id, holder_name=agent.holder.name if agent.holder else None)


def _scan_out(agent: SendAgent) -> AgentScanOut | None:
    if not send_queue.is_online(agent):
        return None  # 发送程序都不在了，它上一次传的画面也不作数
    found = wecom_scan.summary(agent.agent_id)
    return AgentScanOut(**found) if found else None


def can_scan(staff: Staff, agent: SendAgent | None) -> bool:
    """二维码等于登录凭据：只有管理员和这个号的手机持有人能看、能让发送电脑刷新 / 点按钮。"""
    return staff.role == Role.ADMIN or (agent is not None and agent.holder_id is not None and agent.holder_id == staff.id)


def _scan_agent(session: Session, agent_id: str, staff: Staff) -> SendAgent:
    agent = session.get(SendAgent, agent_id)
    if not agent:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "发送程序不存在")
    if not can_scan(staff, agent):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有管理员和这个号的手机持有人能看二维码")
    if not send_queue.is_online(agent):
        raise HTTPException(status.HTTP_409_CONFLICT, "这台发送电脑现在离线，发送程序连上工作台后才能操作")
    if wecom_scan.FEATURE not in (agent.features or []):
        raise HTTPException(status.HTTP_409_CONFLICT, "这台发送电脑上的发送程序版本太旧，不会传扫码画面，请先更新")
    return agent


@router.get("/send/agents/{agent_id}/scan/image")
def scan_image(agent_id: str, seq: int | None = None, staff: Staff = Depends(current_staff),
               session: Session = Depends(get_session)) -> Response:
    """发送电脑上企业微信要扫码的画面（PNG）。二维码等于登录凭据：只给管理员和这个号的手机持有人看，浏览器不缓存。"""
    agent = session.get(SendAgent, agent_id)
    if not can_scan(staff, agent):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "只有管理员和这个号的手机持有人能看二维码")
    scan = wecom_scan.current(agent_id) if agent is not None and send_queue.is_online(agent) else None
    if scan is None or scan.image is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "现在没有要扫码的画面")
    return Response(scan.image, media_type="image/png",
                    headers={"Cache-Control": "no-store, private", "X-Scan-Seq": str(scan.seq)})


@router.post("/send/agents/{agent_id}/scan/refresh")
def scan_refresh(agent_id: str, staff: Staff = Depends(current_staff),
                 session: Session = Depends(get_session)) -> dict:
    """让发送电脑马上刷新二维码（企业微信上有「刷新」就点）并重新截图。"""
    _scan_agent(session, agent_id, staff)
    wecom_scan.queue(agent_id, "refresh", by=staff.name)
    return {"queued": True}


@router.post("/send/agents/{agent_id}/scan/click")
def scan_click(agent_id: str, body: ScanClickIn, staff: Staff = Depends(current_staff),
               session: Session = Depends(get_session)) -> dict:
    """照着管理员在截图上点的位置，在发送电脑的企业微信登录窗口、弹窗上点一下（比如「重新登录」「确定」）。
    只点截图里的企业微信窗口，聊天主界面发送程序不会点。"""
    _scan_agent(session, agent_id, staff)
    scan = wecom_scan.current(agent_id)
    if scan is None or scan.image is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "现在没有要扫码的画面")
    if body.seq != scan.seq:
        raise HTTPException(status.HTTP_409_CONFLICT, "画面已经换了，请看新的画面再点")
    if body.x >= scan.width or body.y >= scan.height:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "点的位置不在画面里")
    wecom_scan.queue(agent_id, "click", seq=body.seq, x=body.x, y=body.y, by=staff.name)
    return {"queued": True}


@router.post("/send/agents/{agent_id}/scan/open")
def scan_open(agent_id: str, staff: Staff = Depends(current_staff),
              session: Session = Depends(get_session)) -> dict:
    """在发送电脑上打开企业微信（没在运行时），或把缩到托盘、最小化的登录窗口打开。"""
    _scan_agent(session, agent_id, staff)
    wecom_scan.queue(agent_id, "open", by=staff.name)
    return {"queued": True}


@router.get("/send/agents", response_model=list[AgentOut])
def list_agents(session: Session = Depends(get_session)) -> list[AgentOut]:
    send_queue.learn_accounts(session, min_interval=60)  # 设置页每 15 秒刷新一次，认号不用那么勤
    session.commit()
    return [agent_out(session, a) for a in send_queue.known_agents(session)]


@router.patch("/send/agents/{agent_id}", response_model=AgentOut)
def edit_agent(agent_id: str, body: AgentPatch, _: Staff = Depends(auth.require_admin),
               session: Session = Depends(get_session)) -> AgentOut:
    agent = session.get(SendAgent, agent_id)
    if not agent:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "发送程序不存在")
    if "team_id" in body.model_fields_set:
        if body.team_id and not session.get(Team, body.team_id):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "分组不存在")
        agent.team_id = body.team_id
    if "account_id" in body.model_fields_set:
        send_queue.set_account(session, agent, body.account_id, "admin" if body.account_id else None)
    if "takes_groups" in body.model_fields_set:
        agent.takes_groups = bool(body.takes_groups)
    if "holder_id" in body.model_fields_set:
        if body.holder_id is not None:
            holder = session.get(Staff, body.holder_id)
            if holder is None or not holder.active:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "没有这个同事，或已停用")
        agent.holder_id = body.holder_id
    session.commit()
    session.refresh(agent)
    return agent_out(session, agent)


@router.delete("/send/agents/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_agent(agent_id: str, _: Staff = Depends(auth.require_admin), session: Session = Depends(get_session)) -> None:
    agent = session.get(SendAgent, agent_id)
    if not agent:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "发送程序不存在")
    if send_queue.is_online(agent):
        raise HTTPException(status.HTTP_409_CONFLICT, "只能删除离线的发送程序")
    session.execute(delete(SendMembership).where(SendMembership.agent_id == agent_id))
    session.execute(delete(GroupSendAgent).where(GroupSendAgent.agent_id == agent_id))
    session.delete(agent)
    session.commit()


@router.get("/send/accounts")
def accounts(_: Staff = Depends(auth.require_admin), session: Session = Depends(get_session)) -> list[dict]:
    """会话存档里出现过的本企业员工号（给「这台电脑登录的是哪个号」下拉用），最近说过话的在前。"""
    from app.channels.wecom.archive import sender_kind

    rows = session.execute(
        select(Message.sender_id, func.max(Message.sent_at), func.max(Message.sender_name))
        .where(Message.channel == Channel.WECOM).group_by(Message.sender_id)
    ).all()
    found = [{"account_id": sender, "name": name, "last_seen": last}
             for sender, last, name in rows if sender and sender_kind(sender) == "internal"]
    found.sort(key=lambda a: send_queue._aware(a["last_seen"]) or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return found[:200]


@router.get("/send/route")
def get_route(channel: Channel, group_id: str, staff: Staff = Depends(current_staff),
              session: Session = Depends(get_session)) -> dict:
    routing.ensure_access(session, staff, channel, group_id)
    team_id = send_queue.handling_team(session, staff, channel, group_id)
    team = session.get(Team, team_id) if team_id else None
    result = send_queue.route(session, channel, group_id, team_id)
    agents = send_queue.known_agents(session)
    rows = []
    for agent in agents:
        own_team = session.get(Team, agent.team_id) if agent.team_id else None
        # 主号在该组、该群的已知成员中确定；未知时采用未知成员。
        group = [a for a in agents if a.team_id == agent.team_id]
        states = [(a, send_queue.membership(session, channel, group_id, a)) for a in group]
        eligible = [a for a, m in states if m is True] or [a for a, m in states if m is None]
        primary = send_queue.primary(session, eligible, channel, group_id, agent.team_id)
        rows.append({"agent_id": agent.agent_id, "label": send_queue.label(agent), "team_id": agent.team_id,
                     "team_name": own_team.name if own_team else None,
                     "member": send_queue.membership(session, channel, group_id, agent),
                     "ready": send_queue.is_ready(agent), "primary": bool(primary and primary.agent_id == agent.agent_id)})
    def brief(agent):
        return {"agent_id": agent.agent_id, "label": send_queue.label(agent)} if agent else None
    chosen = brief(result.agent)
    if chosen:
        chosen["ready"] = send_queue.is_ready(result.agent)
    return {"team_id": team_id, "team_name": team.name if team else None, "agent": chosen,
            "confirm": brief(result.confirm), "message": result.message, "accounts": rows}


@router.put("/send/route", status_code=status.HTTP_204_NO_CONTENT)
def set_route(body: RouteIn, staff: Staff = Depends(auth.require_admin), session: Session = Depends(get_session)) -> None:
    if body.team_id and not session.get(Team, body.team_id):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "分组不存在")
    key = (body.channel, body.group_id, str(body.team_id) if body.team_id else "")
    record = session.get(GroupSendAgent, key)
    if body.agent_id is None:
        if record:
            session.delete(record)
    else:
        agent = session.get(SendAgent, body.agent_id)
        if not agent or agent.team_id != body.team_id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "发送程序不存在或不属于这个组")
        if not record:
            record = GroupSendAgent(channel=body.channel, group_id=body.group_id, team_key=key[2])
            session.add(record)
        record.agent_id, record.updated_by, record.updated_at = body.agent_id, staff.name, send_queue._now()
    session.commit()

def _suggestion(session: Session, suggestion_id: uuid.UUID, staff: Staff) -> Suggestion:
    sug = session.get(Suggestion, suggestion_id, with_for_update=True)
    if sug is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "建议不存在")
    msg = session.get(Message, sug.message_id)
    routing.ensure_access(session, staff, msg.channel, msg.group_id)
    return sug


@router.post("/suggestions/{suggestion_id}/resend", response_model=SuggestionOut)
def resend(suggestion_id: uuid.UUID, body: ResendIn | None = None, staff: Staff = Depends(current_staff),
           session: Session = Depends(get_session)) -> Suggestion:
    """自动发送失败或取消后，确认再发一次。"""
    sug = _suggestion(session, suggestion_id, staff)
    try:
        new = send_queue.resend(session, sug, staff.name, staff, body.agent_id if body else None)
    except send_queue.AlreadyLanded as exc:
        session.commit()  # 已改成已发出
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except (send_queue.SendRejected, send_queue.ReportConflict) as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, send_queue.rejection_detail(exc) if isinstance(exc, send_queue.SendRejected) else str(exc)) from exc
    session.commit()
    send_queue.kick(new)
    return sug


@router.post("/suggestions/{suggestion_id}/cancel-send", response_model=SuggestionOut)
def cancel_send(suggestion_id: uuid.UUID, staff: Staff = Depends(current_staff),
                session: Session = Depends(get_session)) -> Suggestion:
    """取消还在排队的自动发送。"""
    sug = _suggestion(session, suggestion_id, staff)
    try:
        send_queue.cancel(session, sug)
    except send_queue.ReportConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    return sug


@router.post("/suggestions/{suggestion_id}/mark-manual-sent", response_model=SuggestionOut)
def mark_manual_sent(suggestion_id: uuid.UUID, staff: Staff = Depends(current_staff),
                     session: Session = Depends(get_session)) -> Suggestion:
    """自动发送失败或取消后，技术支持已复制到企业微信手动发出。"""
    sug = _suggestion(session, suggestion_id, staff)
    try:
        send_queue.mark_manual(session, sug)
    except send_queue.ReportConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    return sug


def attachments_of(session: Session, task: SendTask) -> list[Attachment]:
    ids = [uuid.UUID(a) for a in task.attachment_ids or []]
    found = {a.id: a for a in session.scalars(select(Attachment).where(Attachment.id.in_(ids)))} if ids else {}
    return [found[i] for i in ids if i in found]


def task_out(session: Session, task: SendTask, landed: "send_queue.Landed | None | bool" = False) -> SendTaskOut:
    """landed：这条在聊天记录里对应的消息；不传时现查（已发出的才查）。"""
    if landed is False:
        landed = send_queue.landed(session, [task]).get(task.id) if task.status == SendStatus.SENT else None
    feishu_label = None
    if task.channel == Channel.FEISHU:
        from app.channels.feishu import listener
        from app.models import FeishuChat
        chat = session.get(FeishuChat, task.group_id)
        bot_name = listener.bot_name(chat.app_id if chat else None)
        feishu_label = f"飞书机器人（{bot_name}）" if bot_name else "飞书机器人"
    if task.channel == Channel.DINGTALK:
        from app.channels.dingtalk import self_info
        name = self_info(session).get("user_name")
        feishu_label = f"钉钉账号（{name}）" if name else "钉钉账号"
    if task.channel == Channel.POPO:
        feishu_label = f"泡泡账号（{settings.popo_account_name}）"
    attachments = attachments_of(session, task)
    return SendTaskOut(
        partially_sent=task.status == SendStatus.FAILED and send_queue.confirmed_parts(task) > 0,
        id=task.id, suggestion_id=task.suggestion_id, content=task.content,
        agent_id=task.agent_id, assigned_agent=task.assigned_agent, handoff=task.handoff,
        agent_label=feishu_label if task.channel in (Channel.FEISHU, Channel.DINGTALK, Channel.POPO) else (send_queue.label(agent) if (agent := session.get(SendAgent, task.agent_id or task.assigned_agent)) else (task.agent_id or task.assigned_agent)) if (task.agent_id or task.assigned_agent) else None,
        attachments=[AttachmentOut.model_validate(a) for a in attachments],
        archived_file_indexes=list(landed.file_indexes) if landed and len(attachments) == len(task.attachment_ids or []) else [],
        mentions=[MentionIn.model_validate(m) for m in task.mentions or []],
        status=task.status, error=task.error, warning=task.warning, created_by=task.created_by,
        created_at=task.created_at, finished_at=task.finished_at,
        recall_status=task.recall_status, recall_error=task.recall_error, recall_by=task.recall_by,
        recall_until=send_queue.recall_until(session, task) if task.status == SendStatus.SENT else None,
        message_ids=[m.id for m in landed.messages] if landed else [],
        landed=bool(landed and landed.complete),
        quote=QuoteOut(**brief) if (brief := quotes.brief(session.get(Message, task.quote_message_id)
                                                          if task.quote_message_id else None)) else None,
        quote_mode=task.quote_mode,
        can_edit=task.channel in (Channel.DINGTALK, Channel.FEISHU) and _edit_block(session, task) is None,
        edited_at=task.edited_at, edited_by=task.edited_by,
    )


def _edit_block(session: Session, task: SendTask) -> str | None:
    """能不能在渠道里直接改这条：能改返回 None，不能改返回原因。企业微信没有修改接口，只能撤回后重新编辑。"""
    if task.channel == Channel.DINGTALK:
        from app.channels.dingtalk.sending import edit_block
        return edit_block(task)
    if task.channel == Channel.FEISHU:
        return send_queue.feishu_edit_block(session, task)
    return "企业微信的消息改不了，请撤回后重新编辑"


def _task(session: Session, task_id: uuid.UUID, staff: Staff) -> SendTask:
    task = session.get(SendTask, task_id, with_for_update=True)
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "发送记录不存在")
    routing.ensure_access(session, staff, task.channel, task.group_id)
    return task


@router.post("/send-tasks/{task_id}/resend", response_model=SendTaskOut)
def resend_task(task_id: uuid.UUID, body: ResendIn | None = None, staff: Staff = Depends(current_staff),
                session: Session = Depends(get_session)) -> SendTaskOut:
    """发送失败或取消后，确认再发一次。"""
    try:
        new = send_queue.resend_task(session, _task(session, task_id, staff), staff.name, staff, body.agent_id if body else None)
    except send_queue.AlreadyLanded as exc:
        session.commit()  # 已改成已发出
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    except (send_queue.SendRejected, send_queue.ReportConflict) as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, send_queue.rejection_detail(exc) if isinstance(exc, send_queue.SendRejected) else str(exc)) from exc
    session.commit()
    send_queue.kick(new)
    return task_out(session, new)


@router.post("/send-tasks/{task_id}/cancel", response_model=SendTaskOut)
def cancel_task(task_id: uuid.UUID, staff: Staff = Depends(current_staff),
                session: Session = Depends(get_session)) -> SendTaskOut:
    task = _task(session, task_id, staff)
    try:
        send_queue.cancel_task(session, task)
    except send_queue.ReportConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    return task_out(session, task)


@router.post("/send-tasks/{task_id}/recall", response_model=SendTaskOut)
def recall_task(task_id: uuid.UUID, staff: Staff = Depends(current_staff),
                session: Session = Depends(get_session)) -> SendTaskOut:
    """撤回已发出的消息（已确认）：由发出它的发送电脑在企业微信里右键撤回。只有发这条的人和管理员能撤回。"""
    task = _task(session, task_id, staff)
    try:
        send_queue.request_recall(session, task, staff)
    except send_queue.SendRejected as exc:
        session.rollback()
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(exc)) from exc
    except send_queue.ReportConflict as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    send_queue.kick_recall(task)
    return task_out(session, task)


@router.post("/send-tasks/{task_id}/edit", response_model=SendTaskOut)
def edit_task(task_id: uuid.UUID, body: EditSentIn, staff: Staff = Depends(current_staff),
              session: Session = Depends(get_session)) -> SendTaskOut:
    """直接改已发出的钉钉、飞书文字消息（「重新编辑」）：群里那条就地改掉，不撤回重发。只有发这条的人和管理员能改。"""
    from app import mentions
    from app.channels.dingtalk import sending as dingtalk_sending

    task = _task(session, task_id, staff)
    if not send_queue.can_recall(staff, task):
        raise HTTPException(status.HTTP_403_FORBIDDEN, f"只有发这条的人（{task.created_by or '未知'}）或管理员能修改")
    if task.channel not in (Channel.DINGTALK, Channel.FEISHU):
        raise HTTPException(status.HTTP_409_CONFLICT, "企业微信的消息改不了，请撤回后重新编辑")
    content = mentions.clean(body.content)
    try:
        at = mentions.check(task.channel, content, body.mentions)
    except mentions.MentionError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from exc
    try:
        if task.channel == Channel.FEISHU:
            send_queue.edit_feishu(session, task, content, at, staff.name)
        else:
            dingtalk_sending.edit(session, task, content, at, staff.name)
    except (send_queue.ReportConflict, send_queue.SendRejected) as exc:
        session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    return task_out(session, task)


@router.post("/send-tasks/{task_id}/mark-manual-sent", response_model=SendTaskOut)
def dismiss_task(task_id: uuid.UUID, staff: Staff = Depends(current_staff),
                 session: Session = Depends(get_session)) -> SendTaskOut:
    """失败或取消后，已自己在企业微信里发出（或不用再发）。"""
    task = _task(session, task_id, staff)
    try:
        send_queue.dismiss_task(session, task)
    except send_queue.ReportConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    session.commit()
    return task_out(session, task)


# ---------- 电脑端发送程序（需口令） ----------


def require_agent(authorization: str = Header(default="")) -> None:
    if not settings.send_agent_token:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "服务端未启用自动发送（SEND_AGENT_TOKEN 未配置）")
    expected = f"Bearer {settings.send_agent_token}"
    if not hmac.compare_digest(authorization.encode(), expected.encode()):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "发送程序口令不正确")


agent_router = APIRouter(prefix="/api/agent", dependencies=[Depends(require_agent)])


@agent_router.post("/heartbeat")
def heartbeat(body: AgentHeartbeatIn, session: Session = Depends(get_session)) -> dict:
    send_queue.heartbeat(session, body.agent_id, body.wecom_ready, body.detail, body.version)
    # commands：管理员在工作台点的「刷新二维码」「打开企业微信」等，交给发送程序照做（旧版发送程序不看这一项）
    return {"ok": True, "commands": wecom_scan.take(body.agent_id)}


@agent_router.post("/scan")
def agent_scan(body: AgentScanIn) -> dict:
    """发送程序传上来企业微信要扫码的画面；kind=none 表示不用扫了（扫完登录上了），马上清掉。
    画面只放在内存里，不写数据库、不写日志。"""
    if body.kind == "none":
        wecom_scan.clear(body.agent_id)
        return {"ok": True}
    image = None
    if body.image:
        try:
            image = base64.b64decode(body.image, validate=True)
        except (binascii.Error, ValueError):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "画面不是 base64") from None
        if not image.startswith(b"\x89PNG\r\n\x1a\n"):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "画面要是 PNG")
        if len(image) > wecom_scan.MAX_IMAGE_BYTES:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "画面太大")
    wecom_scan.put(body.agent_id, body.kind, body.note, image, body.width if image else 0, body.height if image else 0,
                   body.qr if image else None, body.seq, body.expires_in)
    return {"ok": True}


CLAIM_POLL_SECONDS = 0.5  # 发送程序等任务时，服务端多久看一次有没有新任务。三台发送电脑每台每 0.1 秒查一次时，
# 光这一项就占后台一成 CPU（12-16 实测），页面请求跟着排队；多等不到半秒对发一条消息（几秒）没有影响
CLAIM_SWEEP_SECONDS = 5  # 等任务期间多久清理一次过期任务


async def _nap(seconds: float) -> None:
    await asyncio.sleep(seconds)


def _shown_as(session: Session, task: SendTask) -> list[str]:
    from app.channels.wecom import friends, single

    if task.channel != Channel.WECOM or not single.is_single(task.group_id):
        return []
    return friends.shown_as(session, task.group_id, task.group_name)


@agent_router.post("/claim", response_model=AgentClaimOut)
async def claim(body: AgentClaimIn, request: Request, session: Session = Depends(get_session)) -> AgentClaimOut:
    """领取下一条任务。wait > 0 时没有任务不立刻返回，最多等 wait 秒：一有任务（并且限速允许）马上交给发送程序。

    这样确认发送后不用等发送程序下一次来问（原来每 3 秒问一次，平均要多等 1.5 秒）。
    等待期间发送程序要是断开了（比如被关掉），就不再领任务，免得把任务交给一个已经不在的程序。
    """

    return await _claim(body, request, session, recall_only=False)


@agent_router.post("/claim-recall", response_model=AgentClaimOut)
async def claim_recall(body: AgentClaimIn, request: Request, session: Session = Depends(get_session)) -> AgentClaimOut:
    """发送间隔内只领撤回。独立路径让旧服务端返回 404，不会忽略新参数而领走普通任务。"""
    return await _claim(body, request, session, recall_only=True)


async def _claim(body: AgentClaimIn, request: Request, session: Session, *, recall_only: bool) -> AgentClaimOut:
    from app.channels.wecom import single

    def attempt() -> tuple[AgentClaimOut | None, float]:
        # 撤回有时限，先看有没有要撤回的（只交给发出那几条的这台、并且会撤回的新版发送程序）
        if task := send_queue.claim_recall(session, body.agent_id, body.features):
            return AgentClaimOut(task=None, retry_after=0, recall=AgentRecall(
                id=task.id, chat_type="single" if task.channel == Channel.WECOM and single.is_single(task.group_id) else "group", group_name=task.group_name, content=task.content,
                attachments=[AttachmentOut.model_validate(a) for a in attachments_of(session, task)],
                mentions=[MentionIn.model_validate(m) for m in task.mentions or []],
                sent_at=task.finished_at, deadline=task.recall_deadline,
                recent=recent_chat(session, task.channel, task.group_id),
                shown_as=_shown_as(session, task), auto_at=send_queue.auto_at(session, task))), 0
        if recall_only:
            session.rollback()
            return None, 0
        task, retry_after = send_queue.claim(session, body.agent_id, body.features)
        if task is None:
            session.rollback()  # 等待期间不占着数据库事务
            return None, retry_after
        quoted = session.get(Message, task.quote_message_id) if task.quote_message_id else None
        native = quoted is not None and task.quote_mode != "text"
        return AgentClaimOut(task=AgentTask(
            id=task.id, chat_type="single" if task.channel == Channel.WECOM and single.is_single(task.group_id) else "group", channel=task.channel, group_id=task.group_id, group_name=task.group_name,
            # 旧版发送程序不会引用：claim 已标成在开头写明引用的话，这里直接把那几行加进要发的文字
            content=task.content if native or quoted is None else quotes.with_prefix(quoted, task.content),
            created_at=task.created_at,
            attachments=[AttachmentOut.model_validate(a) for a in attachments_of(session, task)],
            mentions=mentions.for_agent(session, task, body.agent_id),
            quote=agent_quote(session, quoted, task.agent_id) if native else None,
            recent=recent_chat(session, task.channel, task.group_id),
            shown_as=_shown_as(session, task)), retry_after=0), 0

    def has_queued() -> bool:
        found = (not recall_only and send_queue.has_queued(session, body.agent_id)) or send_queue.has_recall(
            session, body.agent_id)
        session.rollback()
        return found

    await run_in_threadpool(send_queue.note_features, session, body.agent_id, body.features)
    deadline = time.monotonic() + body.wait
    swept = time.monotonic()
    while True:
        out, retry_after = await run_in_threadpool(attempt)
        if out is not None:
            return out
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return AgentClaimOut(task=None, retry_after=retry_after)
            await _nap(min(left, retry_after if retry_after > 0 else CLAIM_POLL_SECONDS))
            if await request.is_disconnected():
                return AgentClaimOut(task=None, retry_after=0)
            # 限速的时间到了、来了新任务、或者该清理过期任务了，才去认真领一次
            if (retry_after > 0 or time.monotonic() - swept >= CLAIM_SWEEP_SECONDS
                    or await run_in_threadpool(has_queued)):
                swept = time.monotonic()
                break


RECENT_CHAT_DAYS = 14
RECENT_CHAT_COUNT = 8
RECENT_CHAT_MIN = 8  # 去掉标点空白后不到这么多字的不给（「好的谢谢」这种哪个群都有，核对不出是哪个群）
RECENT_CHAT_CHARS = 300


def recent_chat(session: Session, channel: Channel, group_id: str | None) -> list[str]:
    """这个企业微信群最近几条文字消息（新的在前）。

    发送电脑上的企业微信号给群设了备注时，搜群名只搜得到一个显示成备注的群（12-07 长安汽车群显示成「自助分析」）。
    新版发送程序点开它，拿聊天里看得到的和这几条对一对，对上了才发；旧版不看这一项。单聊、钉钉、飞书不给。
    """
    from app.channels.wecom import single

    if channel != Channel.WECOM or not group_id or single.is_single(group_id):
        return []
    since = datetime.now(timezone.utc) - timedelta(days=RECENT_CHAT_DAYS)
    rows = session.scalars(
        select(Message.content)
        .where(Message.channel == Channel.WECOM, Message.group_id == group_id, Message.msg_type == MessageType.TEXT,
               Message.recalled_at.is_(None), Message.sent_at >= since)
        .order_by(Message.sent_at.desc()).limit(5 * RECENT_CHAT_COUNT))
    out: list[str] = []
    for content in rows:
        text = " ".join(quotes.own_text(content or "").split())[:RECENT_CHAT_CHARS]
        if len(re.sub(r"[\W_]", "", text)) < RECENT_CHAT_MIN or text in out:
            continue
        out.append(text)
        if len(out) >= RECENT_CHAT_COUNT:
            break
    return out


def agent_quote(session: Session, msg: Message, agent_id: str | None) -> AgentQuote:
    agent = session.get(SendAgent, agent_id) if agent_id else None
    att = msg.attachment
    return AgentQuote(
        sender_name=quotes.who(msg), msg_type=msg.msg_type.value,
        content=quotes.own_text(msg.content) if msg.msg_type.value == "text" else "",
        filename=att.filename if att and msg.msg_type.value == "file" else None,
        size=att.size if att and msg.msg_type.value == "file" else None,
        attachment=AttachmentOut.model_validate(att) if att and msg.msg_type.value == "image" else None,
        sent_at=msg.sent_at, from_self=bool(agent and agent.account_id and agent.account_id == msg.sender_id),
        prefix=quotes.prefix(msg))


@agent_router.post("/tasks/{task_id}/result")
def result(task_id: uuid.UUID, body: AgentResultIn, session: Session = Depends(get_session)) -> dict:
    try:
        task = send_queue.report(session, task_id, body.agent_id, body.ok, body.error, body.warning, body.nothing_sent,
                                 body.reason, body.quote_mode)
    except send_queue.ReportConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    return {"ok": True, "status": task.status.value}


@agent_router.post("/tasks/{task_id}/recall-result")
def recall_result(task_id: uuid.UUID, body: AgentRecallResultIn, session: Session = Depends(get_session)) -> dict:
    try:
        task = send_queue.report_recall(session, task_id, body.agent_id, body.ok, body.error, body.recalled)
    except send_queue.ReportConflict as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    if task is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "任务不存在")
    return {"ok": True, "status": task.recall_status}
