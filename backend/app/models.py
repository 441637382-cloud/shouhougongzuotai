"""统一消息模型：企业微信、钉钉、飞书的群消息都归一成 Message。"""

import enum
import uuid
from datetime import date, datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, Enum, ForeignKey, Index, Integer, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from app.config import settings
from app.db import Base, UTCDateTime


class Channel(str, enum.Enum):
    WECOM = "wecom"  # 企业微信
    DINGTALK = "dingtalk"  # 钉钉
    FEISHU = "feishu"  # 飞书
    POPO = "popo"  # 泡泡


class MessageType(str, enum.Enum):
    TEXT = "text"
    IMAGE = "image"
    FILE = "file"
    VIDEO = "video"
    OTHER = "other"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Attachment(Base):
    """图片、文件：技术支持上传准备发出的，或从渠道下载的客户发来的。文件存在 settings.attachment_dir 下。"""

    __tablename__ = "attachments"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    filename: Mapped[str] = mapped_column(String(255))
    mime: Mapped[str] = mapped_column(String(128))
    size: Mapped[int]
    sha256: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(16), comment="upload：工作台上传；channel：从渠道下载")
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)

    extracted_text: Mapped[str | None] = mapped_column(Text)
    extract_status: Mapped[str | None] = mapped_column(String(16))
    extract_error: Mapped[str | None] = mapped_column(Text)
    extract_model: Mapped[str | None] = mapped_column(String(128))
    extracted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    @property
    def is_image(self) -> bool:
        return self.mime.startswith("image/")


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        # 同一渠道的同一条消息只入库一次（回调重试去重）
        UniqueConstraint("channel", "external_id", name="uq_message_channel_external_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), index=True)
    external_id: Mapped[str] = mapped_column(String(128), comment="渠道侧消息 ID")

    group_id: Mapped[str] = mapped_column(String(128), index=True, comment="渠道侧群 ID")
    group_name: Mapped[str | None] = mapped_column(String(256))
    is_external_group: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否外部群（客户群）")

    sender_id: Mapped[str] = mapped_column(String(128), comment="渠道侧发送人 ID")
    sender_name: Mapped[str | None] = mapped_column(String(128))

    msg_type: Mapped[MessageType] = mapped_column(
        Enum(MessageType, native_enum=False, length=16), default=MessageType.TEXT
    )
    content: Mapped[str] = mapped_column(Text, comment="归一后的文本内容")

    sent_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True, comment="渠道侧发送时间")
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)

    raw: Mapped[dict | None] = mapped_column(JSON, comment="渠道原始报文，便于排查与回溯")
    attachment_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("attachments.id", ondelete="SET NULL"), comment="图片、文件等的本地副本"
    )
    media_error: Mapped[str | None] = mapped_column(Text, comment="图片、文件下载失败的原因")
    recalled_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="发的人在群里撤回了这条（会话存档里的撤回记录）")
    reactions: Mapped[list | None] = mapped_column(JSON, comment="群里有人对这条点的表情回应（钉钉）：[{emoji, users, count}]，只显示、不算回复")
    reactions_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="表情回应最近一次变化（聊天记录页据此刷新）")
    record: Mapped[dict | None] = mapped_column(
        JSON, comment="转发的聊天记录展开：{title, items:[{kind, at, text, name, size, attachment, error}]}，图片文件下载后填 attachment")
    attachment: Mapped[Attachment | None] = relationship(lazy="selectin")


class SuggestionStatus(str, enum.Enum):
    GENERATING = "generating"  # AI 生成中
    READY = "ready"  # 已生成，待技术支持处理
    FAILED = "failed"  # 生成失败
    ADOPTED = "adopted"  # 原样采纳
    EDITED = "edited"  # 修改后采纳
    DISMISSED = "dismissed"  # 忽略（无需回复）
    CLOSED = "closed"  # 结束会话时还没回复，随会话一起结束
    MERGED = "merged"  # 已并入同一轮的另一条建议
    ANSWERED = "answered"  # 之后我方在群里回了话（工作台发出，或直接在企业微信、钉钉、飞书里说），这条一并算已回复


# 还没处理完的建议；结束会话时这些随会话结束
OPEN_SUGGESTION = {SuggestionStatus.GENERATING, SuggestionStatus.READY, SuggestionStatus.FAILED}


class SendStatus(str, enum.Enum):
    QUEUED = "queued"  # 已确认发送，等待电脑端发送程序领取
    SENDING = "sending"  # 发送程序正在操作企业微信
    SENT = "sent"  # 已发出
    FAILED = "failed"  # 发送失败（或结果未知），需要人工处理
    CANCELLED = "cancelled"  # 排队时被取消
    MANUAL = "manual"  # 自动发送失败/取消后，技术支持已手动发送


class Suggestion(Base):
    """AI 对一条客户消息给出的回复建议，以及技术支持的处理结果。"""

    __tablename__ = "suggestions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("messages.id", ondelete="CASCADE"), unique=True)
    status: Mapped[SuggestionStatus] = mapped_column(
        Enum(SuggestionStatus, native_enum=False, length=16), default=SuggestionStatus.GENERATING, index=True
    )

    duty: Mapped[str | None] = mapped_column(String(16))
    duty_reason: Mapped[str | None] = mapped_column(Text)
    duty_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    sides_done: Mapped[list | None] = mapped_column(JSON)
    covers: Mapped[list | None] = mapped_column(JSON)
    merged_into: Mapped[uuid.UUID | None] = mapped_column()
    question: Mapped[str | None] = mapped_column(Text)
    content: Mapped[str | None] = mapped_column(Text, comment="AI 建议回复")
    can_answer: Mapped[bool | None] = mapped_column(Boolean, comment="AI 是否有把握回答")
    confidence: Mapped[str | None] = mapped_column(String(16), comment="high / medium / low")
    reason: Mapped[str | None] = mapped_column(Text, comment="AI 的判断依据或需要补充的信息")
    model: Mapped[str | None] = mapped_column(String(64))
    error: Mapped[str | None] = mapped_column(Text)
    knowledge: Mapped[list | None] = mapped_column(
        JSON, comment="生成时从售后数字人查到的参考知识（不含全文），cited 标出建议实际引用的"
    )
    knowledge_error: Mapped[str | None] = mapped_column(Text, comment="知识库没查成的原因")
    knowledge_note: Mapped[str | None] = mapped_column(Text, comment="没查知识库的原因（寒暄、没配置、没查到）")
    needs_reply: Mapped[bool | None] = mapped_column(Boolean, comment="AI 判断这条消息是否需要回复")
    auto_dismissed: Mapped[bool] = mapped_column(Boolean, default=False, comment="AI 判为无需回复、自动标记的")
    reopened_by: Mapped[str | None] = mapped_column(String(64), comment="把 AI 自动标记的无需回复改回待回复的人")
    fold_note: Mapped[str | None] = mapped_column(
        Text, comment="待回复收敛：AI 看这一轮和后面最新一轮是同一件事（或不用单独回），并了过去，这里记理由")
    # 采纳情况：实际发出的回复和 AI 原建议比，exact 原样采纳 / minor 小改 / major 大改 / unused 未用
    adoption: Mapped[str | None] = mapped_column(String(16), index=True)
    adoption_score: Mapped[float | None] = mapped_column(comment="实际回复和 AI 原建议的相似度，0～1")
    via_chat: Mapped[bool] = mapped_column(Boolean, default=False, comment="回复是和 AI 对话润色出来的")
    profile: Mapped[dict | None] = mapped_column(JSON, comment="生成时带给 AI 的客户档案摘要：{customer, summary}")
    # 查的是哪个产品的知识（bi 有数 / zs 知数 / ed 数据中台）、怎么定的、依据
    products: Mapped[list | None] = mapped_column(JSON)
    product_source: Mapped[str | None] = mapped_column(
        String(16), comment="manual 管理员指定 / group 群名 / ai AI 判断 / all 几个都查 / override 客服改的")
    product_reason: Mapped[str | None] = mapped_column(Text)
    product_override: Mapped[list | None] = mapped_column(JSON, comment="客服在建议卡上改成的产品，重新生成时用它")
    product_original: Mapped[dict | None] = mapped_column(
        JSON, comment="客服改之前的判断 {products, source, reason}，留作评测")
    product_corrected_by: Mapped[str | None] = mapped_column(String(64))
    images: Mapped[list | None] = mapped_column(
        JSON, comment="依据文档里的截图 [{url, section, ref, doc_title, doc_url}]，公开帮助文档上的，可随回复发出")
    ticket_hint: Mapped[str | None] = mapped_column(Text)
    ticket_id: Mapped[uuid.UUID | None] = mapped_column()
    ticket: Mapped["Ticket | None"] = relationship(primaryjoin="foreign(Suggestion.ticket_id) == Ticket.id", viewonly=True)

    reply_kind: Mapped[str | None] = mapped_column(String(8), index=True)
    ai_ready: Mapped[bool | None] = mapped_column(Boolean, comment="实际回复时 AI 建议是否已生成")
    ack_content: Mapped[str | None] = mapped_column(Text)
    acked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    acked_by: Mapped[str | None] = mapped_column(String(64), comment="第一次接住客户的人")
    waived_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="已接住的这一轮标了「不用再答复」的时间")
    waived_by: Mapped[str | None] = mapped_column(String(64), comment="标「不用再答复」的人")
    same_meaning: Mapped[bool | None] = mapped_column(Boolean)
    short_reply: Mapped[str | None] = mapped_column(Text)
    unused_reason: Mapped[str | None] = mapped_column(String(16))
    unused_reason_by: Mapped[str | None] = mapped_column(String(64))

    @property
    def awaiting_answer(self) -> bool:
        from app.ai.followup import awaiting
        return awaiting(self)

    final_content: Mapped[str | None] = mapped_column(Text, comment="实际发出的回复")
    delivery: Mapped[str | None] = mapped_column(String(16), comment="manual：复制后人工发送；agent：由电脑端发送程序自动发送")
    # 自动发送进度（取最近一次发送任务的状态，或 manual：改为人工发送）
    send_status: Mapped[SendStatus | None] = mapped_column(Enum(SendStatus, native_enum=False, length=16), index=True)
    send_error: Mapped[str | None] = mapped_column(Text)
    send_agent: Mapped[str | None] = mapped_column(String(160))
    sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    note: Mapped[str | None] = mapped_column(Text, comment="处理备注（早期转人工时填的）")
    # AI 没答上：进「待补知识」，用来补知识、提高命中率。记第一次的原因和触发的人
    missed: Mapped[str | None] = mapped_column(String(16), comment="rewritten / own / transfer / escalated")
    missed_by: Mapped[str | None] = mapped_column(String(64))
    missed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
    handled_by: Mapped[str | None] = mapped_column(String(64))
    handled_at: Mapped[datetime | None] = mapped_column(UTCDateTime())

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)

    candidate: Mapped["KnowledgeCandidate | None"] = relationship(lazy="selectin", viewonly=True, uselist=False)


class BlindReview(Base):
    """每周抽一批上周的问答。只把客户问题和 AI 建议给同产品线的另一位同事看（不给当时回这条的人）。"""

    __tablename__ = "blind_reviews"
    __table_args__ = (UniqueConstraint("week", "suggestion_id", name="uq_blind_reviews_week_suggestion"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    week: Mapped[str] = mapped_column(String(10))
    suggestion_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("suggestions.id", ondelete="CASCADE"), index=True)
    reviewer: Mapped[str] = mapped_column(String(64), index=True)
    line: Mapped[str | None] = mapped_column(
        String(8), comment="按哪条产品线分的：bi 有数/知数给 BI 组评，ed 数据中台给中台组评；认不出为空（评的人可以转组）")
    verdict: Mapped[str | None] = mapped_column(String(16))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    judged_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class SendTask(Base):
    """一次自动发送：由电脑端发送程序操作官方企业微信客户端，把回复发到对应的群。"""

    __tablename__ = "send_tasks"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    suggestion_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("suggestions.id", ondelete="CASCADE"), index=True, comment="回复的是哪条 AI 建议；直接在会话里发的为空"
    )
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16))
    group_id: Mapped[str] = mapped_column(String(128), index=True)
    group_name: Mapped[str] = mapped_column(String(256), comment="群在客户端里显示的名字，发送前用它核对")
    content: Mapped[str] = mapped_column(Text, default="")
    attachment_ids: Mapped[list | None] = mapped_column(JSON, comment="要一起发出的图片、文件，按顺序")
    external_ids: Mapped[list | None] = mapped_column(JSON)
    mentions: Mapped[list | None] = mapped_column(
        JSON, comment="文字里要真正 @ 的群成员 [{user_id, name, kind}]，按在文字里出现的先后")
    status: Mapped[SendStatus] = mapped_column(
        Enum(SendStatus, native_enum=False, length=16), default=SendStatus.QUEUED, index=True
    )
    agent_id: Mapped[str | None] = mapped_column(String(64), comment="领取任务的发送程序")
    assigned_agent: Mapped[str | None] = mapped_column(String(64))
    team_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"))
    tried_agents: Mapped[list | None] = mapped_column(JSON)
    handoff: Mapped[str | None] = mapped_column(Text)
    auto_retries: Mapped[int | None] = mapped_column(Integer, default=0, comment="确定没发出后自动重试了几次")
    retry_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="自动重试：到这个时间才交给发送程序")
    error: Mapped[str | None] = mapped_column(Text)
    warning: Mapped[str | None] = mapped_column(Text, comment="发出去了、但有没做到的（如有人没 @ 上）")
    timed_out: Mapped[bool] = mapped_column(Boolean, default=False, comment="发送中超时、结果未知")
    replaced_by: Mapped[uuid.UUID | None] = mapped_column(comment="失败后重新发送时，接替它的新任务")
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, index=True)
    claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 撤回：发出后发错了，由发出它的发送程序在企业微信里撤回。queued 等发送程序来领 / recalling 撤回中 /
    # recalled 已撤回 / partial 撤回了一部分（如文字撤了、图片没找到）/ failed 没撤回
    recall_status: Mapped[str | None] = mapped_column(String(16), index=True)
    recall_by: Mapped[str | None] = mapped_column(String(64))
    recall_error: Mapped[str | None] = mapped_column(Text)
    recall_deadline: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="企业微信最晚能撤回到什么时候（估的）")
    recall_requested_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    recall_claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    recall_finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 引用回复：回复的是群里哪条消息。quote_mode 是实际怎么发出的：native 渠道里的真引用 /
    # text 真引用做不到，在回复开头写明引用了谁的哪句话
    quote_message_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("messages.id", ondelete="SET NULL"), comment="引用回复的是哪条群消息")
    quote_mode: Mapped[str | None] = mapped_column(String(16))
    # 发出后直接改了群里那条消息（钉钉「重新编辑」）：最后一次谁、什么时候改的
    edited_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    edited_by: Mapped[str | None] = mapped_column(String(64))


class FeishuChat(Base):
    __tablename__ = "feishu_chats"
    chat_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    app_id: Mapped[str | None] = mapped_column(String(64), comment="用哪个机器人应用收发这个群")
    name: Mapped[str | None] = mapped_column(String(256))
    external: Mapped[bool] = mapped_column(Boolean, default=False)
    bot_in: Mapped[bool] = mapped_column(Boolean, default=False)
    joined_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    left_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_error: Mapped[str | None] = mapped_column(Text)


class DingTalkChat(Base):
    __tablename__ = "dingtalk_chats"
    cid: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(256))
    external: Mapped[bool] = mapped_column(Boolean, default=False)
    member_count: Mapped[int | None] = mapped_column(Integer)
    in_group: Mapped[bool] = mapped_column(Boolean, default=False)
    joined_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    left_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    last_error: Mapped[str | None] = mapped_column(Text)


class SendAgent(Base):
    """电脑端发送程序的在线状态（心跳）。"""

    __tablename__ = "send_agents"

    agent_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    wecom_ready: Mapped[bool] = mapped_column(Boolean, default=False, comment="企业微信已登录且窗口可用")
    detail: Mapped[str | None] = mapped_column(Text)
    version: Mapped[str | None] = mapped_column(String(32))
    features: Mapped[list | None] = mapped_column(JSON, comment="发送程序会做的事（领任务时报上来的），如 mentions、recall")
    unready_since: Mapped[datetime | None] = mapped_column(UTCDateTime())
    retry_claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    ep_seen_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    account_id: Mapped[str | None] = mapped_column(String(128))
    account_name: Mapped[str | None] = mapped_column(String(128))
    account_source: Mapped[str | None] = mapped_column(String(16))
    team_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"))
    # 这个号所在的群，新会话分给它所属的组（如中台运维专用的「平台-小数」：它在的群都归中台运维组）
    takes_groups: Mapped[bool | None] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), default=_utcnow)
    # 这个企业微信号的手机在谁手上：企业微信要扫码时泡泡也提醒他，他也能在工作台看这台的二维码、扫码
    holder_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    holder: Mapped["Staff | None"] = relationship(lazy="selectin", foreign_keys=[holder_id])
    # 这台以前登录过的企业微信号（换号前的，如 12-18 一号机从数帆小易换回原号小易）：它们以前发的消息仍算这个组的号
    former_accounts: Mapped[list | None] = mapped_column(JSON)


class GroupSendAgent(Base):
    __tablename__ = "group_send_agents"
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    team_key: Mapped[str] = mapped_column(String(36), primary_key=True, default="")
    agent_id: Mapped[str] = mapped_column(String(64))
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class SendMembership(Base):
    __tablename__ = "send_memberships"
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    member: Mapped[bool] = mapped_column(Boolean)
    source: Mapped[str] = mapped_column(String(16))
    account_id: Mapped[str | None] = mapped_column(String(128))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class PopoGroup(Base):
    """收到过事件的泡泡群；管理员可以暂停接收。"""

    __tablename__ = "popo_groups"

    group_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    last_event_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    receiving: Mapped[bool] = mapped_column(Boolean, default=True)
    # 收到过「群内全部会话消息」事件：这个群已在泡泡开发者后台开通；没开通的只收得到 @ 机器人的
    all_messages: Mapped[bool] = mapped_column(Boolean, default=False)
    last_error: Mapped[str | None] = mapped_column(Text)


class GroupName(Base):
    """技术支持在工作台里手动填写的群名。渠道接口查不到群名时（如外部群没有查询权限）用它，
    要和群在客户端里显示的名字一致，自动发送靠它找群。"""

    __tablename__ = "group_names"

    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(256))
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class Role(str, enum.Enum):
    ADMIN = "admin"  # 管理员：看全部会话，管成员、群负责人和设置
    SUPPORT = "support"  # 技术支持：处理分给自己的会话
    DEVELOPER = "developer"  # 开发：只看运营看板，不接会话、不接工单，别的页面和接口都进不去


# 「开发」分组：开发角色的人放这个组。启动时没有就建上；它不对应产品线、不接群，选组长、运维搭档、发送号时不列出
DEV_TEAM = "开发"


class StaffStatus(str, enum.Enum):
    ONLINE = "online"  # 在线：可以接新会话
    AWAY = "away"  # 离开：不接新会话


class Team(Base):
    """分组，如 BI 组、中台组（含运维）。负责人不在线时，会话分给同组的人。"""

    __tablename__ = "teams"
    __table_args__ = (Index("uq_teams_ops_for_team_id", "ops_for_team_id", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(32), unique=True)
    sort: Mapped[int] = mapped_column(default=0)
    lead_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    ops_for_team_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"))
    # 泡泡里同事问的都算内部问题：这条产品线的泡泡会话、工单默认给他（单个群另设了群负责人的按群负责人）
    popo_owner_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    ops_for_team: Mapped["Team | None"] = relationship(remote_side=[id], foreign_keys=[ops_for_team_id])
    lead: Mapped["Staff | None"] = relationship(foreign_keys=[lead_id])
    popo_owner: Mapped["Staff | None"] = relationship(foreign_keys=[popo_owner_id])

    @property
    def ops_for_team_name(self) -> str | None:
        return self.ops_for_team.name if self.ops_for_team else None

    @property
    def is_dev(self) -> bool:
        return self.name == DEV_TEAM

    @property
    def lead_name(self) -> str | None:
        return self.lead.name if self.lead else None

    @property
    def line(self) -> str | None:
        """对应的产品线：bi、ed；运维、开发这类组没有。"""
        from app import knowledge_owners

        return knowledge_owners.line_of_team(self)

    @property
    def popo_owner_name(self) -> str | None:
        return self.popo_owner.name if self.popo_owner else None


class Staff(Base):
    """工作台成员（技术支持、管理员），用账号密码登录。"""

    __tablename__ = "staff"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(32), unique=True, comment="姓名，显示在处理记录里")
    username: Mapped[str] = mapped_column(String(64), unique=True, comment="登录账号")
    email: Mapped[str | None] = mapped_column(String(128))
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(Enum(Role, native_enum=False, length=16), default=Role.SUPPORT)
    team_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"))
    active: Mapped[bool] = mapped_column(Boolean, default=True, comment="停用后不能登录")
    status: Mapped[StaffStatus] = mapped_column(
        Enum(StaffStatus, native_enum=False, length=16), default=StaffStatus.ONLINE, comment="自己切换的在线状态"
    )
    last_seen: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="最近一次打开工作台")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    team: Mapped[Team | None] = relationship(lazy="selectin", foreign_keys=[team_id])
    sso_account: Mapped["SsoAccount | None"] = relationship(lazy="selectin", viewonly=True)

    @property
    def can_own(self) -> bool:
        """在用、不是开发：能当群负责人、接会话和工单。开发即使还挂着群负责人，也按没设负责人处理。"""
        return self.active and self.role != Role.DEVELOPER


class SsoAccount(Base):
    """公司单点登录账号（网易 OpenID 的 sub，即邮箱前缀）和工作台成员的对应。

    staff_id 为空：这个公司账号登录过，但还没绑定成员，等管理员在团队设置里绑定。
    """

    __tablename__ = "sso_accounts"

    subject: Mapped[str] = mapped_column(String(255), primary_key=True, comment="公司账号，统一小写")
    staff_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"), unique=True)
    fullname: Mapped[str | None] = mapped_column(String(64), comment="公司登记的姓名")
    email: Mapped[str | None] = mapped_column(String(255))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    last_login_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="最近一次用公司账号登录（含没绑定被挡回去的）")


class SsoState(Base):
    """单点登录发起时的一次性 state（浏览器 Cookie 里放原文，这里只存它的 SHA-256），回调时核对后删掉。"""

    __tablename__ = "sso_states"

    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    nonce: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())


class LoginToken(Base):
    """登录凭证：浏览器 Cookie 里放原文，这里只存它的 SHA-256。"""

    __tablename__ = "login_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())


class Conversation(Base):
    """群里的一次会话。

    客户发来要处理的消息时，按群里的发送号给每组各分一人。技术支持也可以主动发起（started_by）。
    还有同事处理时只结束自己这边。最后一人结束时，群里还没回复的客户消息随会话结束。
    """

    __tablename__ = "conversations"
    __table_args__ = (
        Index("ix_conversations_group", "channel", "group_id", "ended_at"),
        # 一个群同时只有一个进行中的会话
        Index("uq_conversations_open", "channel", "group_id", unique=True,
              postgresql_where=text("ended_at IS NULL"), sqlite_where=text("ended_at IS NULL")).ddl_if(dialect=("postgresql", "sqlite")),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16))
    group_id: Mapped[str] = mapped_column(String(128))
    opened_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="为空表示进行中")
    ended_by: Mapped[str | None] = mapped_column(String(64), comment="谁结束的")
    closed_count: Mapped[int] = mapped_column(default=0, comment="随会话结束的未回复客户消息数")
    started_by: Mapped[str | None] = mapped_column(String(64), comment="技术支持主动发起的：谁发起的；客户先发的为空")
    left_teams: Mapped[list[str] | None] = mapped_column(
        JSON(none_as_null=True), comment="自己点了结束的组，客户再发消息前不补人")
    handlers: Mapped[list["ConversationHandler"]] = relationship(
        lazy="selectin", cascade="all, delete-orphan", passive_deletes=True,
        order_by=lambda: (ConversationHandler.assigned_at, ConversationHandler.staff_id))


class ConversationHandler(Base):
    """谁在处理会话里的哪一份。跨组转给同事后，负责的组不变。"""

    __tablename__ = "conversation_handlers"

    conversation_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True)
    staff_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("staff.id", ondelete="CASCADE"), primary_key=True, index=True)
    team_id: Mapped[uuid.UUID | None] = mapped_column(comment="负责哪个组那一份")
    assigned_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, index=True)
    # 被点名请来协助的（泡泡 #57，像七鱼的申请协助）：不占哪个组的那一份，能看能回，结束只结束自己
    assist: Mapped[bool] = mapped_column(default=False)
    staff: Mapped["Staff"] = relationship(lazy="selectin")


class ConversationLabel(Base):
    """每个会话上一次整理的结果。群后来换了客户，也能看出当时整理给了谁。"""

    __tablename__ = "conversation_labels"

    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True)
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16))
    group_id: Mapped[str] = mapped_column(String(128))
    customer: Mapped[str | None] = mapped_column(String(100))
    status: Mapped[str] = mapped_column(String(16))  # ok 已整理 / skip 没有要整理的 / failed 失败
    error: Mapped[str | None] = mapped_column(String(300))
    signature: Mapped[str] = mapped_column(String(64))
    feedback: Mapped[str] = mapped_column(String(16), default="neutral")
    issue_count: Mapped[int] = mapped_column(default=0)
    model: Mapped[str | None] = mapped_column(String(128))
    labeled_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    attempts: Mapped[int] = mapped_column(default=0)


class ConversationIssue(Base):
    """客户能看到的一条问题。同一件事的追问、补充和致谢都算在这里。"""

    __tablename__ = "conversation_issues"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16))
    group_id: Mapped[str] = mapped_column(String(128))
    customer: Mapped[str | None] = mapped_column(String(100))
    seq: Mapped[int]
    first_at: Mapped[datetime] = mapped_column(UTCDateTime(), index=True)
    last_at: Mapped[datetime] = mapped_column(UTCDateTime())
    suggestion_ids: Mapped[list] = mapped_column(JSON, default=list)
    product: Mapped[str] = mapped_column(String(16))
    module: Mapped[str] = mapped_column(String(64), default="")
    category: Mapped[str] = mapped_column(String(32), default="")
    summary: Mapped[str] = mapped_column(String(60))
    resolution: Mapped[str] = mapped_column(String(80), default="")
    resolved: Mapped[str] = mapped_column(String(16))  # resolved 已解决 / partial 部分解决 / pending 待跟进
    handler: Mapped[str | None] = mapped_column(String(64))
    first_response_seconds: Mapped[int | None]
    ticket_numbers: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class ConversationTakeover(Base):
    """技术支持把别人手上的会话接过来（「我来接」）：谁、从谁手里、什么时候。聊天记录里显示一条分隔线，被接走的人收到提醒。"""

    __tablename__ = "conversation_takeovers"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16))
    group_id: Mapped[str] = mapped_column(String(128))
    by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    by_name: Mapped[str] = mapped_column(String(64))
    from_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"), index=True)
    from_name: Mapped[str] = mapped_column(String(64))
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, index=True)


class ConversationJoin(Base):
    __tablename__ = "conversation_joins"
    __table_args__ = (Index("ix_conversation_joins_group_at", "channel", "group_id", "at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), index=True)
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16))
    group_id: Mapped[str] = mapped_column(String(128))
    staff_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    staff_name: Mapped[str] = mapped_column(String(64))
    by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    by_name: Mapped[str | None] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))
    side: Mapped[str] = mapped_column(String(16))
    team_name: Mapped[str | None] = mapped_column(String(32), comment="按组拉人时的组名")
    from_name: Mapped[str | None] = mapped_column(String(64))
    reason: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class GroupOwner(Base):
    """群负责人：这个群的新会话先分给负责人；负责人不在线时分给同组的人。"""

    __tablename__ = "group_owners"

    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), index=True)
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)
    owner: Mapped["Staff"] = relationship(lazy="selectin")


class GroupTeamOwner(Base):
    """某个组在这个群的负责人，如中台运维按任务表的运维负责人。

    群按号分到这个组（群里有勾了「所在群归本组」的号）时，会话先给他：他在线给他，不在线给同组在线、手上最少的人，
    同组都不在线还是给他。他也能在群列表里看到这个群。"""

    __tablename__ = "group_team_owners"

    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    team_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("teams.id", ondelete="CASCADE"), primary_key=True)
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), index=True)
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)
    owner: Mapped["Staff"] = relationship(lazy="selectin")


class GroupLineOwner(Base):
    """混合群（如 BI + 中台）按产品线分的负责人：这个群里有数/知数的问题归 BI 负责人，数据中台的归中台负责人。

    目前用在知识库：候选知识、待补知识按来源群和产品分给对应的人审核。没设的用群负责人。"""

    __tablename__ = "group_line_owners"

    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    line: Mapped[str] = mapped_column(String(8), primary_key=True, comment="bi 有数和知数 / ed 数据中台")
    owner_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), index=True)
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)
    owner: Mapped["Staff"] = relationship(lazy="selectin")


class GroupProduct(Base):
    """管理员给群指定的产品（有数 bi / 知数 zs / 数据中台 ed，可以多个）。查知识时优先于群名和 AI 判断。"""

    __tablename__ = "group_products"

    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    products: Mapped[list] = mapped_column(JSON, comment="如 [\"ed\"]、[\"bi\", \"zs\"]")
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class SyncCursor(Base):
    """渠道拉取进度（如企业微信会话存档的 seq）。"""

    __tablename__ = "sync_cursors"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(128))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)



# ---------- 和 AI 对话、回流、相似问答 ----------


class SuggestionChat(Base):
    """技术支持和 AI 的对话：客服说自己的方案或要点，AI 写成可以发给客户的回复。只给技术支持看。"""

    __tablename__ = "suggestion_chats"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    suggestion_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("suggestions.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(8), comment="staff：技术支持；ai：AI 写的回复")
    content: Mapped[str] = mapped_column(Text)
    note: Mapped[str | None] = mapped_column(Text, comment="AI 给技术支持的一句说明（不发给客户）")
    operator: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class CandidateStatus(str, enum.Enum):
    PROPOSED = "proposed"  # AI 判断是通用问题：检查都没问题的在观察（客户没再追问就自动收录）；早期版本等回复的人确认
    PENDING = "pending"  # 等同事审核：自动检查拿不准的（见 auto_flags），或有人手动改为收录的
    APPROVED = "approved"  # 审核通过：工作台生成建议时会用，并写入售后数字人
    REJECTED = "rejected"  # 审核不通过
    RETIRED = "retired"  # 通过后又停用
    DECLINED = "declined"  # 回复的人觉得不用沉淀
    NOT_GENERAL = "not_general"  # AI 判断不是通用问题（闲聊、个案），可以改为收录


class KnowledgeCandidate(Base):
    """候选知识：技术支持改过 AI 建议后发出的问答，AI 整理成通用的问答对，审核通过才写入。"""

    __tablename__ = "knowledge_candidates"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    suggestion_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("suggestions.id", ondelete="CASCADE"), unique=True)
    ticket_id: Mapped[uuid.UUID | None] = mapped_column()
    ticket: Mapped["Ticket | None"] = relationship(primaryjoin="foreign(KnowledgeCandidate.ticket_id) == Ticket.id", viewonly=True)

    @property
    def ticket_number(self) -> str | None:
        return self.ticket.number if self.ticket else None

    status: Mapped[CandidateStatus] = mapped_column(
        Enum(CandidateStatus, native_enum=False, length=16), default=CandidateStatus.PROPOSED, index=True
    )
    # AI 整理后的通用问答，确认和审核时可以改
    title: Mapped[str] = mapped_column(String(256), default="")
    question: Mapped[str] = mapped_column(Text, default="")
    answer: Mapped[str] = mapped_column(Text, default="")
    branch: Mapped[str] = mapped_column(String(8), default="通用", comment="适用分支：有数 / 知数 / 数据中台 / 通用")
    kind: Mapped[str] = mapped_column(String(16), default="how_to", comment="how_to / fact / troubleshoot / not_supported")
    module: Mapped[str] = mapped_column(String(64), default="")
    reason: Mapped[str | None] = mapped_column(Text, comment="AI 判断是否通用的依据")
    # 旧纠错卡的原始字段，审核后同步时保留可见范围和约束
    legacy_card: Mapped[dict | None] = mapped_column(JSON)
    # 原始材料（审核时对照看）
    customer_question: Mapped[str] = mapped_column(Text, default="", comment="客户原话")
    customer_reply: Mapped[str] = mapped_column(Text, default="", comment="客户实际收到的回复")
    ai_suggestion: Mapped[str | None] = mapped_column(Text, comment="AI 原建议")
    group_name: Mapped[str | None] = mapped_column(String(256))
    # 经手的人
    author: Mapped[str | None] = mapped_column(String(64), comment="回复客户的人")
    confirmed_by: Mapped[str | None] = mapped_column(String(64), comment="确认加入候选知识的人")
    confirmed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    reviewer: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    review_note: Mapped[str | None] = mapped_column(Text)
    # 待审核时「转给别人审」指定的人（12-16 用户定：默认谁回复谁审，可以转给别的同事）；空 = 按默认规则
    review_assignee_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("staff.id", ondelete="SET NULL"), comment="转给谁审核；空则回复人审，回复人不是技术支持时按群负责人")
    review_assigned_by: Mapped[str | None] = mapped_column(String(64), comment="谁转的")
    review_assigned_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    updated_by: Mapped[str | None] = mapped_column(String(64), comment="最后改问答内容的人")
    # 写入售后数字人（BI 纠错卡）；知数暂不支持写入，只在工作台用
    card_id: Mapped[str | None] = mapped_column(String(128))
    synced_version: Mapped[str | None] = mapped_column(String(64), comment="已写入的卡库版本")
    synced_status: Mapped[str | None] = mapped_column(String(16), comment="写入时卡片的状态：confirmed / retired")
    synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    # 分级审核（app/ai/auto_review.py）：大部分自动收录，拿不准的才请同事看
    auto_state: Mapped[str | None] = mapped_column(
        String(16),
        comment="unchecked 待检查 / observing 观察中 / auto 自动收录 / manual 转人工 / duplicate 和已有知识重复；空是早期版本的")
    auto_flags: Mapped[list | None] = mapped_column(JSON, comment="转人工的原因代码，见 auto_review.FLAG_LABELS")
    auto_note: Mapped[str | None] = mapped_column(Text, comment="自动审核的依据：AI 的理由、客户后续反应、下架原因")
    auto_related: Mapped[dict | None] = mapped_column(JSON, comment="冲突或重复的已有知识 {kind, id, title, answer}")
    auto_due_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="观察到什么时候")

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class Embedding(TypeDecorator):
    """向量：PostgreSQL 用 pgvector，其他数据库（测试用的 SQLite）存成 JSON 列表。"""

    impl = JSON
    cache_ok = True

    def __init__(self, dim: int):
        super().__init__()
        self.dim = dim

    def load_dialect_impl(self, dialect):
        if dialect.name == "postgresql":
            from pgvector.sqlalchemy import Vector

            return dialect.type_descriptor(Vector(self.dim))
        return dialect.type_descriptor(JSON(none_as_null=True) if dialect.name == "mysql" else JSON())

    def process_bind_param(self, value, dialect):
        return None if value is None else [float(x) for x in value]

    def process_result_value(self, value, dialect):
        return None if value is None else [float(x) for x in value]


class QaEntry(Base):
    """相似问答检索用的一条问答：技术支持发出过的回复（reply），或审核通过的工作台知识（knowledge）。"""

    __tablename__ = "qa_entries"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    source: Mapped[str] = mapped_column(String(16), index=True, comment="reply / knowledge")
    suggestion_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("suggestions.id", ondelete="CASCADE"), unique=True, comment="reply：哪条建议的回复"
    )
    message_id: Mapped[uuid.UUID | None] = mapped_column(comment="reply：回复的客户消息")
    candidate_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("knowledge_candidates.id", ondelete="CASCADE"), unique=True, comment="knowledge：哪条工作台知识"
    )
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    branch: Mapped[str | None] = mapped_column(String(8))
    group_name: Mapped[str | None] = mapped_column(String(256))
    author: Mapped[str | None] = mapped_column(String(64))
    embedding: Mapped[list | None] = mapped_column(Embedding(settings.embedding_dim))
    model: Mapped[str | None] = mapped_column(String(64), comment="生成向量的模型，换模型后要重建")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


# ---- 回复建议评测：一批固定的题，后台直接跑生成建议的流程再打分，不发到任何群 ----


class EvalCase(Base):
    """评测题。题库从评测集文件导入（不进代码仓库：内容来自客户问题，虽已脱敏），按题库名（如 v1）分开。"""

    __tablename__ = "eval_cases"
    __table_args__ = (UniqueConstraint("set_name", "code"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    set_name: Mapped[str] = mapped_column(String(32), index=True, comment="题库名，如 v1")
    code: Mapped[str] = mapped_column(String(32), comment="题目编号，如 EV-001")
    kind: Mapped[str] = mapped_column(String(16), comment="题型：确认答对 / 多人问过 / 确认答错 / 被追问纠正 / 数字人自认没覆盖 / 工作台真实群 / 是否需要回复")
    area: Mapped[str] = mapped_column(String(16), comment="分块：BI+知数 / 数据中台 / 通用，分数按块分开算")
    branch: Mapped[str] = mapped_column(String(8), default="", comment="有数 / 知数 / 数据中台 / 通用")
    question: Mapped[str] = mapped_column(Text)
    context: Mapped[str] = mapped_column(Text, default="", comment="提问前的几条群聊记录，每行「客户：…」或「技术支持：…」")
    expected: Mapped[str] = mapped_column(Text, default="", comment="期望答案要点")
    must_not: Mapped[str] = mapped_column(Text, default="", comment="不应出现的说法")
    reference: Mapped[str] = mapped_column(Text, default="", comment="数字人当时的回答节选，期望要点为空时作参照")
    expected_keys: Mapped[list | None] = mapped_column(JSON, comment="依据文档或纠错卡的编号，检索查到其一即算查到")
    expect_reply: Mapped[bool | None] = mapped_column(Boolean, comment="是否需要回复题：期望的判断")
    data: Mapped[dict | None] = mapped_column(JSON, comment="导入时的整条记录（来源、依据链接等），页面上展示用")
    sort: Mapped[int] = mapped_column(default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True, comment="重新导入时文件里没有了的题停用")
    source: Mapped[str] = mapped_column(String(16), default="import", server_default="import")
    source_ref: Mapped[str | None] = mapped_column(String(80), index=True)
    added_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), default=_utcnow)
    added_version: Mapped[int | None] = mapped_column()
    retired_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    retired_version: Mapped[int | None] = mapped_column()
    retire_reason: Mapped[str | None] = mapped_column(String(16))
    # 题目向量只在补题查重时用；平时读题不取，免得评测页每次拉几百条向量
    embedding: Mapped[list | None] = mapped_column(Embedding(settings.embedding_dim), deferred=True)
    embedding_model: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class EvalSetVersion(Base):
    __tablename__ = "eval_set_versions"
    __table_args__ = (UniqueConstraint("set_name", "version"),)
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    set_name: Mapped[str] = mapped_column(String(32), index=True)
    version: Mapped[int] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    by: Mapped[str] = mapped_column(String(64))
    added: Mapped[int] = mapped_column()
    retired: Mapped[int] = mapped_column()
    total: Mapped[int] = mapped_column()
    areas: Mapped[dict] = mapped_column(JSON)
    note: Mapped[str | None] = mapped_column(Text)
    changes: Mapped[list] = mapped_column(JSON)


class EvalIntake(Base):
    __tablename__ = "eval_intake"
    source_ref: Mapped[str] = mapped_column(String(80), primary_key=True)
    set_name: Mapped[str] = mapped_column(String(32))
    outcome: Mapped[str] = mapped_column(String(16))
    case_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("eval_cases.id", ondelete="SET NULL"))
    note: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class EvalRun(Base):
    """一轮评测。后台重启时没跑完的会接着跑。"""

    __tablename__ = "eval_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    set_name: Mapped[str] = mapped_column(String(32))
    areas: Mapped[list | None] = mapped_column(JSON, comment="只跑哪几块，空表示全部")
    set_version: Mapped[int | None] = mapped_column()
    case_ids: Mapped[list | None] = mapped_column(JSON, comment="开始时确定的题目快照")
    status: Mapped[str] = mapped_column(String(16), default="running", comment="running / stopping / stopped / done")
    total: Mapped[int] = mapped_column(default=0)
    started_by: Mapped[str | None] = mapped_column(String(64))
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    model: Mapped[str | None] = mapped_column(String(64), comment="生成建议用的模型")
    note: Mapped[str | None] = mapped_column(Text, comment="这一轮改了什么，方便以后对比")


class EvalResult(Base):
    """一道题在一轮评测里的结果。"""

    __tablename__ = "eval_results"
    __table_args__ = (UniqueConstraint("run_id", "case_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_runs.id", ondelete="CASCADE"), index=True)
    case_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("eval_cases.id", ondelete="CASCADE"))
    question: Mapped[str | None] = mapped_column(Text)
    error: Mapped[str | None] = mapped_column(Text, comment="建议没生成出来的原因")
    reply: Mapped[str | None] = mapped_column(Text)
    can_answer: Mapped[bool | None] = mapped_column(Boolean)
    confidence: Mapped[str | None] = mapped_column(String(16))
    needs_reply: Mapped[bool | None] = mapped_column(Boolean)
    reason: Mapped[str | None] = mapped_column(Text)
    knowledge: Mapped[list | None] = mapped_column(JSON, comment="查到的参考知识（同建议上的记录格式）")
    knowledge_error: Mapped[str | None] = mapped_column(Text)
    retrieval_rank: Mapped[int | None] = mapped_column(comment="依据文档排在查到的第几条；没查到为空")
    verdict: Mapped[str | None] = mapped_column(String(16), comment="对 / 部分对 / 错 / 没答上；是否需要回复题为 判断对 / 判断错")
    verdict_reason: Mapped[str | None] = mapped_column(Text)
    passed: Mapped[bool | None] = mapped_column(Boolean)
    seconds: Mapped[float | None] = mapped_column()
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


# ---- 客户档案：从售后系统、运维门户只读同步来的客户资料，加上团队自己写的补充 ----


class CustomerProfile(Base):
    """一家客户的档案（按售后系统里的客户简称）。每次同步整体替换，工作台里只读。

    只存档案卡要显示的字段：账号密码、访问地址、IP、连接串、金额、客户联系人一律不同步。
    """

    __tablename__ = "customer_profiles"

    name: Mapped[str] = mapped_column(String(100), primary_key=True, comment="客户简称，和售后系统一致")
    companies: Mapped[list | None] = mapped_column(JSON, comment="签约公司（可能有多家，含集成商、代理商）")
    level: Mapped[str | None] = mapped_column(String(20), comment="重要 / 次重要 / 普通")
    industry: Mapped[str | None] = mapped_column(String(100), comment="客户分组：金融 / 通用")
    sales: Mapped[str | None] = mapped_column(String(60))
    purchased: Mapped[list | None] = mapped_column(JSON, comment="已购产品")
    business_status: Mapped[str | None] = mapped_column(String(20), comment="商务状态：售后 / 售前 / 过保 / 流失 / 交付")
    maintenance: Mapped[list | None] = mapped_column(
        JSON, comment="按产品线的维保：[{line, status, structure, next_expire, expire}]")
    environments: Mapped[list | None] = mapped_column(
        JSON, comment="环境：[{product, tech_support, ops_support, instances: [{env, version, confirmed_at}]}]")
    cluster_type: Mapped[str | None] = mapped_column(String(40), comment="集群类型，如 NDH全家桶、对接CDH/CDP")
    synced_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class MaintenanceReport(Base):
    """每次生成独立留档。取数快照与可编辑正文分开，刷新沿用生成时的服务记录开关。"""

    __tablename__ = "maintenance_reports"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    customer: Mapped[str] = mapped_column(String(100), index=True)
    start: Mapped[date]
    end: Mapped[date]
    records: Mapped[bool] = mapped_column(Boolean, default=True)
    title: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="draft")
    data: Mapped[dict] = mapped_column(JSON)
    content: Mapped[dict] = mapped_column(JSON)
    version: Mapped[int] = mapped_column(default=1)
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    created_by: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    updated_by: Mapped[str | None] = mapped_column(String(32))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    deleted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class WecomContact(Base):
    __tablename__ = "wecom_contacts"

    external_userid: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str | None] = mapped_column(String(128))
    type: Mapped[int | None] = mapped_column()
    corp_name: Mapped[str | None] = mapped_column(String(255))
    corp_full_name: Mapped[str | None] = mapped_column(String(255))
    follow: Mapped[dict | None] = mapped_column(JSON)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class WecomFriend(Base):
    """发送号（数帆小易、平台-小数、平台-小帆）的企业微信好友：发起会话时能选还没在工作台聊过的好友（12-16）。
    后台定时从企业微信客户联系接口同步，好友删了这里也删。"""

    __tablename__ = "wecom_friends"

    account_id: Mapped[str] = mapped_column(String(128), primary_key=True, comment="我们的企业微信号 userid")
    external_userid: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), comment="这个号里显示的名字：备注，没备注用微信名")
    nickname: Mapped[str | None] = mapped_column(String(128), comment="好友自己的微信名")
    corp_name: Mapped[str | None] = mapped_column(String(255))
    type: Mapped[int | None] = mapped_column(comment="1 微信，2 企业微信")
    added_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="什么时候加的好友")
    customer: Mapped[str | None] = mapped_column(String(100), comment="对上的客户简称（公司名、所在的群、备注），定不了为空")
    customer_candidates: Mapped[list | None] = mapped_column(JSON, comment="像好几家客户时的候选")
    groups: Mapped[list | None] = mapped_column(
        JSON, comment="在哪些企业微信群里（群成员名单、说过话的），最近有消息的在前：[{id, name, customer}]")
    synced_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class CustomerGroupLink(Base):
    """群对应哪家客户。自动对上的每次同步更新；人工选的（manual）同步不覆盖。"""

    __tablename__ = "customer_group_links"

    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    customer: Mapped[str | None] = mapped_column(String(100), index=True, comment="客户简称；为空表示没对上")
    source: Mapped[str] = mapped_column(String(16), comment="bind 售后系统群绑定 / tasks 任务表群对照 / manual 人工选")
    candidates: Mapped[list | None] = mapped_column(JSON, comment="对不准时的几个候选客户，等人选")
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class CustomerNote(Base):
    """团队在档案上写的补充（note），或报的资料有误（error，管理员去源头改好后删掉）。"""

    __tablename__ = "customer_notes"
    __table_args__ = (Index("ix_customer_notes_group", "channel", "group_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    customer: Mapped[str | None] = mapped_column(String(100), index=True, comment="写的时候群对应的客户；没对上为空")
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16))
    group_id: Mapped[str] = mapped_column(String(128), comment="在哪个群的档案上写的")
    kind: Mapped[str] = mapped_column(String(8), default="note", comment="note 补充 / error 资料有误")
    content: Mapped[str] = mapped_column(Text)
    author: Mapped[str] = mapped_column(String(64))
    author_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class ServiceRecord(Base):
    """售后系统里的一条服务记录（七鱼时代起，每次服务一句话小结），按企业微信群对上。只读同步。"""

    __tablename__ = "service_records"
    __table_args__ = (Index("ix_service_records_group", "chat_id", "served_on"),)

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False, comment="售后系统里的记录编号")
    customer_name: Mapped[str | None] = mapped_column(String(255), comment="按源系统群绑定对上的客户简称")
    chat_id: Mapped[str] = mapped_column(String(128), comment="企业微信群 chat_id")
    served_on: Mapped[str] = mapped_column(String(10), comment="服务日期 YYYY-MM-DD")
    category: Mapped[str | None] = mapped_column(String(32))
    description: Mapped[str | None] = mapped_column(Text)
    solution: Mapped[str | None] = mapped_column(Text)
    resolved: Mapped[int | None] = mapped_column(comment="0 待跟进 / 1 已解决 / 2 部分解决 / 空 未评定")
    staff_name: Mapped[str | None] = mapped_column(String(64))
    source_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class TokenUsage(Base):
    """工作台调用一次模型接口消耗的 token（见 app/ai/usage.py）。"""

    __tablename__ = "token_usage"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, index=True)
    purpose: Mapped[str] = mapped_column(String(32), comment="用途，见 app.ai.usage.PURPOSES")
    model: Mapped[str] = mapped_column(String(128))
    input_tokens: Mapped[int] = mapped_column(default=0)
    output_tokens: Mapped[int] = mapped_column(default=0)
    cached_tokens: Mapped[int] = mapped_column(default=0, comment="输入里命中缓存的部分（计价更便宜）")
    ok: Mapped[bool] = mapped_column(Boolean, default=True, comment="调用是否成功；失败的通常不计 token")
    estimated: Mapped[bool] = mapped_column(Boolean, default=False, comment="接口没返回用量，按字数估的")
    is_eval: Mapped[bool] = mapped_column(Boolean, default=False, comment="评测里的调用，不算线上")
    duration_ms: Mapped[int | None]
    error: Mapped[str | None] = mapped_column(String(300))
    channel: Mapped[str | None] = mapped_column(String(16))
    group_id: Mapped[str | None] = mapped_column(String(128))
    group_name: Mapped[str | None] = mapped_column(String(255))


class ModelPrice(Base):
    """模型单价（元 / 百万 token），管理员在「模型用量」页填，用来估算费用。"""

    __tablename__ = "model_prices"

    model: Mapped[str] = mapped_column(String(128), primary_key=True)
    input_price: Mapped[float] = mapped_column(default=0)
    output_price: Mapped[float] = mapped_column(default=0)
    cached_price: Mapped[float | None] = mapped_column(comment="命中缓存的输入单价；空表示按输入单价算")
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class SenderAlias(Base):
    """渠道给不了真名的人，管理员填的真名。

    飞书里跨企业、对方企业不让应用看成员信息的人，事件、群成员、查消息接口给的都是「用户481061」这样的打码名，
    工作台里（发言人、消息里的 @、引用）改显示这里填的名字。
    """

    __tablename__ = "sender_aliases"

    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    sender_id: Mapped[str] = mapped_column(String(128), primary_key=True, comment="渠道侧发送人 ID（飞书 open_id）")
    name: Mapped[str] = mapped_column(String(128))
    masked: Mapped[str | None] = mapped_column(String(128), comment="渠道给的名字（打码名）")
    set_by: Mapped[str | None] = mapped_column(String(64))
    set_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class ColleagueAccount(Base):
    """用个人微信（或别的外部账号）在客户群里回复的同事。名单上的人按我方处理：不生成建议，说的话算作回复。

    也记管理员认定「不是同事」的外部账号（is_colleague=False）：自动识别和候选都不再算它。
    """

    __tablename__ = "colleague_accounts"

    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    sender_id: Mapped[str] = mapped_column(String(128), primary_key=True, comment="渠道侧发送人 ID（如 wm 开头的微信用户）")
    name: Mapped[str] = mapped_column(String(128), default="", comment="群里显示的名字，加入名单时记下")
    added_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    is_colleague: Mapped[bool] = mapped_column(Boolean, default=True, comment="False：管理员认定是客户，不自动认作同事")
    source: Mapped[str] = mapped_column(String(16), default="manual", comment="manual 人工 / auto 自动识别")
    reason: Mapped[str | None] = mapped_column(String(128), comment="自动识别的依据，如「名字里有「网易」」")


class Ticket(Base):
    __tablename__ = "tickets"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    number: Mapped[str] = mapped_column(String(16), unique=True)
    title: Mapped[str] = mapped_column(String(256))
    kind: Mapped[str] = mapped_column(String(16))
    priority: Mapped[str] = mapped_column(String(4), default="P2")
    product: Mapped[str] = mapped_column(String(16), default="")
    module: Mapped[str] = mapped_column(String(64), default="")
    category: Mapped[str] = mapped_column(String(32), default="")
    customer: Mapped[str] = mapped_column(String(128), default="")
    customer_version: Mapped[str] = mapped_column(String(64), default="")
    environment: Mapped[str] = mapped_column(String(16), default="生产")
    body: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), index=True, default="new")
    close_reason: Mapped[str | None] = mapped_column(String(16))
    merged_into_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("tickets.id", ondelete="SET NULL"))
    source: Mapped[str] = mapped_column(String(16))
    channel: Mapped[Channel | None] = mapped_column(Enum(Channel, native_enum=False, length=16))
    group_id: Mapped[str | None] = mapped_column(String(128))
    group_name: Mapped[str | None] = mapped_column(String(256))
    conversation_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("conversations.id", ondelete="SET NULL"))
    source_suggestion_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("suggestions.id", ondelete="SET NULL"))
    source_message_ids: Mapped[list] = mapped_column(JSON, default=list)
    attachment_ids: Mapped[list] = mapped_column(JSON, default=list)
    # 去掉的截图和文件（12-11 宋奔：聊天里自动带进来的图去不掉）：不再列进「截图和文件」、不随 EP 上传；聊天记录里照样看得到
    hidden_attachment_ids: Mapped[list | None] = mapped_column(JSON)
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    team_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("teams.id", ondelete="SET NULL"))
    creator_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    created_by: Mapped[str] = mapped_column(String(32))
    accepted_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    first_response_due: Mapped[datetime | None] = mapped_column(UTCDateTime())
    resolve_due: Mapped[datetime | None] = mapped_column(UTCDateTime())
    paused_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    paused_seconds: Mapped[int] = mapped_column(default=0)
    first_breached: Mapped[bool] = mapped_column(Boolean, default=False)
    resolve_breached: Mapped[bool] = mapped_column(Boolean, default=False)
    ep_id: Mapped[int | None] = mapped_column(Integer)
    ep_state_code: Mapped[int | None] = mapped_column(Integer)
    ep_submit_state: Mapped[str | None] = mapped_column(String(16))
    ep_submit_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    ep_submit_context: Mapped[dict | None] = mapped_column(JSON)
    ep_number: Mapped[str | None] = mapped_column(String(32))
    ep_status: Mapped[str | None] = mapped_column(String(16))
    ep_filed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    ep_filed_by: Mapped[str | None] = mapped_column(String(32))
    rd_contact: Mapped[str | None] = mapped_column(String(128))  # 研发接口人的泡泡账号（公司邮箱），泡泡卡片发给他
    solution: Mapped[str | None] = mapped_column(Text)
    replied_customer: Mapped[bool] = mapped_column(Boolean, default=False)
    candidate_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("knowledge_candidates.id", ondelete="SET NULL"))
    status_changed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    solved_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    closed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class TicketEvent(Base):
    __tablename__ = "ticket_events"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    actor: Mapped[str] = mapped_column(String(32))
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"))
    kind: Mapped[str] = mapped_column(String(32))
    text: Mapped[str] = mapped_column(Text)
    data: Mapped[dict | None] = mapped_column(JSON)


class TicketCollaborator(Base):
    __tablename__ = "ticket_collaborators"
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), primary_key=True)
    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), primary_key=True)
    added_by: Mapped[str] = mapped_column(String(32))
    added_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class TicketLink(Base):
    __tablename__ = "ticket_links"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    channel: Mapped[Channel | None] = mapped_column(Enum(Channel, native_enum=False, length=16))
    group_id: Mapped[str | None] = mapped_column(String(128))
    group_name: Mapped[str | None] = mapped_column(String(256))
    source_message_ids: Mapped[list] = mapped_column(JSON, default=list)
    suggestion_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("suggestions.id", ondelete="SET NULL"))
    linked_by: Mapped[str] = mapped_column(String(32))
    linked_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class GroupStar(Base):
    """个人特别关注，跟随渠道会话，结束再打开仍保留，不能赋予访问权。"""
    __tablename__ = "group_stars"
    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), primary_key=True)
    channel: Mapped[Channel] = mapped_column(Enum(Channel, native_enum=False, length=16), primary_key=True)
    group_id: Mapped[str] = mapped_column(String(128), primary_key=True)


class TransferUnread(Base):
    """仅新转交写入，每人每个会话至多一行。旧会话不回填。"""
    __tablename__ = "transfer_unread"
    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), primary_key=True)
    conversation_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("conversations.id", ondelete="CASCADE"), primary_key=True)
    transfer_id: Mapped[uuid.UUID] = mapped_column(unique=True)
    assigned_at: Mapped[datetime] = mapped_column(UTCDateTime())


class TicketRead(Base):
    __tablename__ = "ticket_reads"
    ticket_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), primary_key=True)
    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), primary_key=True)
    seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)


class EpJob(Base):
    __tablename__ = "ep_jobs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    method: Mapped[str] = mapped_column(String(8))
    path: Mapped[str] = mapped_column(String(512))
    params: Mapped[dict | None] = mapped_column(JSON)
    json_body: Mapped[object | None] = mapped_column(JSON)
    form: Mapped[dict | None] = mapped_column(JSON)
    files: Mapped[list | None] = mapped_column(JSON)
    email: Mapped[str | None] = mapped_column(String(128))
    purpose: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(16), index=True, default="queued")
    agent_id: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    claimed_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    response_status: Mapped[int | None] = mapped_column(Integer)
    response_type: Mapped[str | None] = mapped_column(String(128))
    response_body: Mapped[str | None] = mapped_column(Text)
    response_base64: Mapped[bool] = mapped_column(Boolean, default=False)
    error: Mapped[str | None] = mapped_column(Text)
    elapsed_ms: Mapped[int | None] = mapped_column(Integer)


class AlertState(Base):
    """通道监控（app/monitor.py）每一项的当前状态：哪一项从什么时候起出问题、通知过几次。重启后接着用，不重复报。"""

    __tablename__ = "alert_states"

    key: Mapped[str] = mapped_column(String(96), primary_key=True)
    group: Mapped[str] = mapped_column(String(32), default="")
    name: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(8), default="ok", comment="ok 正常 / bad 有问题 / off 没启用")
    shown: Mapped[str | None] = mapped_column(String(8), comment="页面上显示的：ok / bad / off / idle（暂时看不出来）")
    detail: Mapped[str | None] = mapped_column(Text)
    since: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="现在这个状态从什么时候开始")
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    notified_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="这次出问题最近一次发出泡泡的时间")
    notify_count: Mapped[int] = mapped_column(Integer, default=0, comment="这次出问题已经通知了几次")
    attempt_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="泡泡发送失败时上次尝试的时间")


class AlertSetting(Base):
    """告警设置（接收人、持续多久才报、多久再提醒、不提醒的项、演练）：键值对，值是 JSON。"""

    __tablename__ = "alert_settings"

    key: Mapped[str] = mapped_column(String(32), primary_key=True)
    value: Mapped[object | None] = mapped_column(JSON)
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class AlertEvent(Base):
    """发出去的每一次告警（出问题、还没恢复、已恢复、测试），页面「最近的告警」用。"""

    __tablename__ = "alert_events"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, index=True)
    kind: Mapped[str] = mapped_column(String(16), comment="problem / repeat / recovery / test")
    title: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text, default="")
    keys: Mapped[list | None] = mapped_column(JSON)
    receivers: Mapped[list | None] = mapped_column(JSON)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    error: Mapped[str | None] = mapped_column(Text)


class PopoFeedback(Base):
    """泡泡群里同事 @ 机器人发来的 bug 和建议（app/popo_feedback.py）：收到就在群里回「收到」，Claude 处理完再回结果。"""

    __tablename__ = "popo_feedback"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    msg_id: Mapped[str] = mapped_column(String(128), unique=True, comment="泡泡消息编号（事件里的 uuid），同一条只收一次")
    event_type: Mapped[str] = mapped_column(String(64))
    group_id: Mapped[str] = mapped_column(String(64), default="", index=True)
    sender: Mapped[str] = mapped_column(String(128), default="", comment="发送人泡泡账号（公司邮箱）")
    sender_name: Mapped[str] = mapped_column(String(64), default="")
    msg_type: Mapped[int | None] = mapped_column(Integer)
    text: Mapped[str] = mapped_column(Text, default="", comment="正文，图片换成 [图片1] 这样的占位")
    images: Mapped[list | None] = mapped_column(JSON, comment="正文里的图片地址；不进日志、不在命令行里打印")
    raw: Mapped[dict | None] = mapped_column(JSON, comment="解密后的事件原样，字段对不上时据此再认")
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, index=True)
    acked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="群里回「收到」的时间")
    ack_error: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="new", comment="new 待处理 / doing 在处理 / done 已处理 / skip 不处理")
    kind: Mapped[str | None] = mapped_column(String(16), comment="bug / suggestion / other，Claude 判断后填；query 是来问进度的，lookup 是问客户版本、当场回了的")
    title: Mapped[str | None] = mapped_column(String(80), comment="一句话概括（AI 起，回进度时用）")
    note: Mapped[str | None] = mapped_column(Text, comment="内部处理记录：判断、PR、上线情况")
    outcome: Mapped[str | None] = mapped_column(Text, comment="对群里说的一句话：修了什么、为什么不做；问进度时带上")
    done_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="标为已处理（已上线）的时间")
    replies: Mapped[list | None] = mapped_column(JSON, comment="机器人在群里回过的话（时间、内容、消息编号）")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class UpgradeRequest(Base):
    """工作台提交给 BI 运维的升级申请。"""

    __tablename__ = "upgrade_requests"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4, comment="申请编号")
    number: Mapped[str] = mapped_column(String(20), unique=True, index=True, comment="申请编号")
    # 不经会话直接提的（会话没接进工作台的客户，12-15）：渠道为空、群编号为空串
    channel: Mapped[Channel | None] = mapped_column(Enum(Channel, native_enum=False, length=16), comment="渠道")
    group_id: Mapped[str] = mapped_column(String(128), default="", comment="群编号")
    group_name: Mapped[str] = mapped_column(String(256), default="", comment="群名")
    customer_name: Mapped[str] = mapped_column(String(100), default="", comment="客户名称")
    customer_id: Mapped[int] = mapped_column(Integer, default=0, comment="旧系统客户编号")
    environment: Mapped[str] = mapped_column(String(32), comment="环境")
    customer_env_id: Mapped[int] = mapped_column(Integer, default=0, comment="客户环境编号")
    environment_instance_id: Mapped[int] = mapped_column(Integer, default=0, comment="环境实例编号")
    environment_name: Mapped[str] = mapped_column(String(255), default="", comment="环境名称")
    business_line: Mapped[str] = mapped_column(String(100), default="", comment="业务线")
    system_name: Mapped[str] = mapped_column(String(255), default="有数BI", comment="系统名称")
    current_version: Mapped[str] = mapped_column(String(64), comment="当前版本")
    target_version: Mapped[str] = mapped_column(String(64), comment="目标版本")
    detail: Mapped[str] = mapped_column(Text, comment="变更内容")
    customer_quote: Mapped[str] = mapped_column(Text, default="", comment="客户原话")
    source_message_ids: Mapped[list] = mapped_column(JSON, default=list, comment="来源消息")
    expected_time_note: Mapped[str] = mapped_column(Text, default="", comment="客户希望的时间")
    expected_start: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="希望开始时间")
    expected_end: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="希望结束时间")
    script_upgrade: Mapped[str] = mapped_column(String(4), default="否", comment="是否升级脚本")
    risk_level: Mapped[str] = mapped_column(String(16), default="low", comment="风险等级")
    risk_control: Mapped[str] = mapped_column(Text, default="", comment="风险控制")
    impact_scope: Mapped[str] = mapped_column(Text, default="", comment="影响范围")
    execute_steps: Mapped[str] = mapped_column(Text, comment="执行步骤")
    rollback_condition: Mapped[str] = mapped_column(Text, comment="回滚条件")
    rollback_plan: Mapped[str] = mapped_column(Text, comment="回滚方案")
    verify_method: Mapped[str] = mapped_column(Text, comment="验证方法")
    applicant_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff.id"), comment="申请人编号")
    applicant_name: Mapped[str] = mapped_column(String(32), comment="申请人姓名")
    approver_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"), comment="通知审批人编号")
    approver_name: Mapped[str | None] = mapped_column(String(32), comment="通知审批人姓名")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True, comment="申请状态")
    reject_reason: Mapped[str | None] = mapped_column(Text, comment="退回原因")
    decided_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"), comment="审批人编号")
    decided_by_name: Mapped[str | None] = mapped_column(String(32), comment="审批人姓名")
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="审批时间")
    change_id: Mapped[int | None] = mapped_column(Integer, comment="旧系统记录编号")
    change_code: Mapped[str | None] = mapped_column(String(128), comment="旧系统显示编号")
    change_status: Mapped[str | None] = mapped_column(String(32), comment="旧系统状态")
    change_progress: Mapped[str | None] = mapped_column(String(32), comment="旧系统进度")
    change_revision: Mapped[int | None] = mapped_column(Integer, comment="旧系统版本号")
    plan_start: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="计划开始时间")
    plan_end: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="计划结束时间")
    executors: Mapped[list] = mapped_column(JSON, default=list, comment="执行人")
    synced_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="同步时间")
    sync_error: Mapped[str | None] = mapped_column(Text, comment="同步错误")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, comment="创建时间")
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow, comment="更新时间")


class UpgradeEvent(Base):
    __tablename__ = "upgrade_events"
    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4, comment="事件编号")
    request_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("upgrade_requests.id", ondelete="CASCADE"), index=True, comment="申请编号")
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"), comment="操作人编号")
    actor_name: Mapped[str] = mapped_column(String(32), comment="操作人")
    kind: Mapped[str] = mapped_column(String(32), comment="事件类型")
    text: Mapped[str] = mapped_column(Text, comment="事件内容")
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, comment="发生时间")


class HelpVideo(Base):
    """「操作演示」页的视频（12-10）：文件存成附件（source=help），登录工作台才能看；管理员上传、替换、删除。"""

    __tablename__ = "help_videos"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(100), comment="标题")
    description: Mapped[str] = mapped_column(Text, default="", comment="说明：什么时候看")
    topic: Mapped[str | None] = mapped_column(String(32), comment="在哪个弹窗放「看演示」入口：upgrade 提交升级 / ticket 转工单、新建工单；一处只放一段")
    attachment_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("attachments.id"), comment="视频文件")
    poster_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("attachments.id", ondelete="SET NULL"), comment="封面（上传时取第 2 秒的画面）")
    duration: Mapped[int | None] = mapped_column(Integer, comment="时长（秒）")
    chapters: Mapped[list] = mapped_column(JSON, default=list, comment="分步：[{at: 秒, title: 标题}]")
    sort: Mapped[int] = mapped_column(Integer, default=0, comment="排序，小的在前")
    created_by: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    updated_by: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, onupdate=_utcnow)


class CustomerIssueLedger(Base):
    __tablename__ = "customer_issue_ledger"
    __table_args__ = (
        Index("ix_ledger_customer_day", "customer", "served_on"),
        Index("ix_ledger_group_day", "channel", "group_id", "served_on"),
        Index("ix_ledger_reason", "source", "skip_reason"),
        Index("ix_ledger_recent", "source", "served_on"),
        Index("ix_ledger_queue", "match_pending", "customer", "served_on", "id"),
        Index("ix_ledger_list", "counted", "served_on", "customer", "source", "happened_at"),
        {"comment": "客户问题总表，统计问题和工时只取 counted=1"},
    )

    id: Mapped[str] = mapped_column(String(80), primary_key=True, comment="来源前缀和原表编号")
    source: Mapped[str] = mapped_column(String(16), comment="来源：workbench会话、record七鱼、ticket工单、task运维任务、workhour人工填报")
    counted: Mapped[bool] = mapped_column(Boolean, comment="是否计入清单和工时")
    skip_reason: Mapped[str | None] = mapped_column(String(16), comment="未计原因：duplicate重复、taken_over已接手、linked已并入、internal内部、no_customer未匹配、vague不明确、checking待比对")
    duplicate_of: Mapped[str | None] = mapped_column(String(80), index=True, comment="并入的问题编号")
    customer: Mapped[str | None] = mapped_column(String(100), comment="档案客户简称")
    customer_raw: Mapped[str] = mapped_column(String(255), default="", comment="来源客户名")
    served_on: Mapped[date] = mapped_column(comment="服务日期（北京时间）")
    happened_at: Mapped[datetime] = mapped_column(UTCDateTime(), comment="排序时间（UTC）")
    channel: Mapped[Channel | None] = mapped_column(Enum(Channel, native_enum=False, length=16), comment="消息渠道")
    group_id: Mapped[str | None] = mapped_column(String(128), comment="服务群编号")
    group_name: Mapped[str | None] = mapped_column(String(255), comment="服务群名")
    product: Mapped[str] = mapped_column(String(32), default="", comment="产品")
    module: Mapped[str] = mapped_column(String(64), default="", comment="模块")
    category: Mapped[str] = mapped_column(String(64), default="", comment="问题类别")
    environment: Mapped[str | None] = mapped_column(String(32), comment="运维环境")
    summary: Mapped[str] = mapped_column(Text, comment="问题小结")
    resolution: Mapped[str | None] = mapped_column(Text, comment="处理结果")
    status: Mapped[str] = mapped_column(String(16), comment="解决情况")
    handler: Mapped[str | None] = mapped_column(String(64), comment="处理人姓名")
    handler_raw: Mapped[str | None] = mapped_column(String(128), comment="来源处理人或邮箱前缀")
    work_minutes: Mapped[int | None] = mapped_column(Integer, comment="登记工时（分钟），非工时来源为并入工时合计，未登记为空")
    first_response_seconds: Mapped[int | None] = mapped_column(Integer, comment="首次响应秒数")
    ticket_numbers: Mapped[str | None] = mapped_column(String(255), comment="关联工单号")
    ep_numbers: Mapped[str | None] = mapped_column(String(255), comment="关联研发单号")
    match_key: Mapped[str | None] = mapped_column(String(64), comment="本行和候选的内容摘要")
    match_tries: Mapped[int] = mapped_column(Integer, default=0, comment="连续比对失败次数")
    source_updated_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), comment="来源更新时间（UTC）")
    synced_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, comment="写入时间（UTC）")
    original_summary: Mapped[str | None] = mapped_column(Text, comment="模型整理前的问题（已打码）")
    original_resolution: Mapped[str | None] = mapped_column(Text, comment="来源里的结果（已打码），模型整理和并入任务前的原文")
    original_status: Mapped[str | None] = mapped_column(String(16), comment="来源里的解决情况，并入的任务办完时 status 改为已解决")
    settle_key: Mapped[str | None] = mapped_column(String(64), comment="还没解决、又有做完的运维任务并入时，问题和任务的内容摘要")
    settled: Mapped[bool | None] = mapped_column(Boolean, comment="并入的任务是否已把客户的事办完，空是还没判断")
    window_start: Mapped[date | None] = mapped_column(comment="任务候选起始日")
    exact_key: Mapped[str | None] = mapped_column(String(64), index=True, comment="人工填报同日同客户同描述摘要")
    description_key: Mapped[str | None] = mapped_column(String(64), comment="原始描述摘要，用于客户改绑后重新判重")
    base_reason: Mapped[str | None] = mapped_column(String(16), comment="规则排除原因，区别于模型判断")
    match_pending: Mapped[bool] = mapped_column(Boolean, default=False, comment="是否等待模型比对")
    match_offset: Mapped[int] = mapped_column(Integer, default=0, comment="已比对的候选数")


class CliToken(Base):
    """命令行工具 wb 的个人令牌：原文只在生成时给本人看一次，这里只存 SHA-256。只能调 /api/cli/v1 的查询接口。"""

    __tablename__ = "cli_tokens"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    staff_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("staff.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(40), comment="本人起的名字，如「公司笔记本」")
    hint: Mapped[str] = mapped_column(String(8), comment="令牌末 4 位，方便本人认")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime())
    last_used_at: Mapped[datetime | None] = mapped_column(UTCDateTime())
    revoked_at: Mapped[datetime | None] = mapped_column(UTCDateTime())


class CliQuery(Base):
    """命令行工具的查询记录：谁、什么时候、查了什么、查到没有。不存返回内容。"""

    __tablename__ = "cli_queries"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    staff_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("staff.id", ondelete="SET NULL"), index=True)
    staff_name: Mapped[str] = mapped_column(String(32))
    token_name: Mapped[str | None] = mapped_column(String(40), comment="用哪个令牌查的；空是在网页登录状态下查的")
    query: Mapped[str] = mapped_column(String(100))
    outcome: Mapped[str] = mapped_column(String(16), default="error", comment="found / candidates / none / error")
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow, index=True)


class DingGroupCatalog(Base):
    """经核验的三号群清单。独立于单号监听器的群表，不触发补拉。"""
    __tablename__ = "ding_group_catalog"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    captured_at: Mapped[datetime] = mapped_column(UTCDateTime())
    synced_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_utcnow)
    groups: Mapped[dict] = mapped_column(JSON)
    customers: Mapped[list] = mapped_column(JSON)
    archived: Mapped[dict] = mapped_column(JSON, default=dict)  # 已退出的群只隐藏，保留末次快照
