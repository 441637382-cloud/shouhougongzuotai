import re
import uuid
from datetime import datetime

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_serializer, field_validator, model_validator

from app import popo
from app.models import CandidateStatus, Channel, MessageType, Role, SendStatus, StaffStatus, SuggestionStatus


# 看不见的控制字符（换行、制表除外）：12-17 企业微信存档里客户「南风」的名字后面带着两个 DEL（0x7F），
# 工作台填「@南风」时带进回复，发送电脑核对输入框对不上，没 @ 上（泡泡 #67）
_CONTROLS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


def strip_controls(text: str) -> str:
    return _CONTROLS.sub("", text)


class MessageIn(BaseModel):
    """渠道适配器归一后的消息，也可由外部系统直接推送。"""

    channel: Channel
    external_id: str = Field(max_length=128)
    group_id: str = Field(max_length=128)
    group_name: str | None = None
    is_external_group: bool = False
    sender_id: str = Field(max_length=128)
    sender_name: str | None = None
    msg_type: MessageType = MessageType.TEXT
    content: str
    sent_at: datetime
    raw: dict | None = None
    record: dict | None = Field(default=None, description="转发的聊天记录展开后的样子：{title, items:[{kind, at, text, name, size, attachment, error}]}（企业微信，泡泡 #48）")

    @field_validator("sender_name", "group_name")
    @classmethod
    def _no_controls(cls, value: str | None) -> str | None:
        return strip_controls(value) if value else value


class AttachmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    filename: str
    mime: str
    size: int
    extract_status: str | None = None
    extracted_text: str | None = None
    extract_error: str | None = None


class Reaction(BaseModel):
    emoji: str
    users: list[str] = Field(default_factory=list, description="点了这个表情的人")
    count: int = 0


class MessageOut(MessageIn):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    received_at: datetime
    raw: dict | None = Field(default=None, exclude=True)
    attachment: AttachmentOut | None = None
    media_error: str | None = None
    recalled_at: datetime | None = Field(default=None, description="发的人在群里撤回了这条")
    reactions: list[Reaction] | None = Field(default=None, description="群里有人对这条点的表情回应（钉钉），只显示、不算回复")
    sent_by: str | None = Field(default=None, description="在工作台发出的：哪位同事发的（发送记录对上了聊天记录里这条）。")
    our_account: bool = Field(default=False, description="我方回客户用的号发的：企业微信发送号（含换号前的）、飞书机器人、钉钉专用号、泡泡公用账号")
    own_account: bool = Field(default=False, description="而且是看的人自己组用的号：会话页放右边，不管是组里哪位同事用它发的"
                              "（中台技术支持看平台-小帆、中台运维看平台-小数、BI 看小易；泡泡 #44、用户 12-18 定）")
    account_team: str | None = Field(default=None, description="这个号是哪个组用的（企业微信发送号才有）")
    quoted_id: uuid.UUID | None = Field(default=None, description="引用回复：被引用的那条在工作台里的编号。知道是哪条才有：工作台里发的、钉钉和飞书的")
    quoted_attachment: AttachmentOut | None = Field(
        default=None, description="被引用的是图片、视频、文件时，那条的附件；不在已加载的聊天记录里也能直接看")

    @field_serializer("media_error")
    def current_file_limit(self, error: str | None) -> str | None:
        """只修正旧的超限提示，不批量改历史数据。新提示下旧网页也会保留重试入口。"""
        if (not error or self.channel != Channel.WECOM or self.msg_type != MessageType.FILE
                or self.attachment or self.recalled_at or (self.raw or {}).get("msgtype") != "file"):
            return error
        old = re.fullmatch(r"文件超过 (\d+)MB，未下载，请到企业微信里查看", error)
        if not old:
            return error
        from app import attachments
        limit = attachments.wecom_file_bytes()
        if int(old[1]) * attachments.MB >= limit:
            return error
        meta = self.raw.get("file")
        if not isinstance(meta, dict) or not meta.get("sdkfileid"):
            return error
        try:
            size = int(meta.get("filesize") or 0)
        except (ValueError, TypeError):
            return error
        if size > limit:
            return f"文件超过 {limit // attachments.MB}MB，未下载，请到企业微信里查看"
        return f"工作台下载上限已提高到 {limit // attachments.MB} MB，可重新下载"

    @computed_field
    @property
    def from_customer(self) -> bool:
        """发送人是客户（否则是本公司员工）。"""
        from app.channels import ADAPTERS

        return ADAPTERS[self.channel].is_customer(self)

    @computed_field
    @property
    def sender_kind(self) -> Literal["internal", "wechat", "wecom", "external", "corp"]:
        """发送人来自哪里：本企业员工 / 微信用户 / 其他企业的企业微信用户 / 渠道分不出细类的外部人员。"""
        from app.channels import ADAPTERS

        return ADAPTERS[self.channel].sender_kind(self)


class KnowledgeRef(BaseModel):
    """生成建议时从售后数字人查到的一条参考知识。"""

    ref: str = Field(description="提示词里的编号，如 K1")
    kind: str = Field(description="card 纠错卡 / manual 产品手册 / faq / ticket 历史工单 / bug 缺陷单 等")
    branch: str = Field(description="适用分支：有数 / 知数 / 数据中台 / 通用")
    title: str
    source_id: str = Field(description="纠错卡的 card_id，或数字人知识库里的文件名")
    url: str | None = Field(default=None, description="原文链接（产品手册、FAQ 是帮助中心，工单是 Overmind）")
    card_status: str | None = Field(default=None, description="纠错卡状态，draft 表示技术支持还没确认")
    snippet: str = ""
    cited: bool = Field(description="建议是否实际引用了这条")
    author: str | None = Field(default=None, description="相似问答：写这条回复或知识的技术支持")
    group_name: str | None = Field(default=None, description="历史回复：当时在哪个群")
    score: float | None = Field(default=None, description="相似问答：和这条消息的相似度")


class CandidateBrief(BaseModel):
    """建议对应的候选知识（回复发出后 AI 判断要不要沉淀）。"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    status: CandidateStatus
    question: str
    auto_state: str | None = None
    auto_due_at: datetime | None = None


class TicketReference(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    number: str
    status: str


class SuggestionOut(BaseModel):
    duty: str | None = None
    duty_reason: str | None = None
    sides_done: list[dict] | None = None
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    message_id: uuid.UUID
    status: SuggestionStatus
    covers: list[uuid.UUID] | None = None
    merged_into: uuid.UUID | None = None
    question: str | None = None
    content: str | None
    can_answer: bool | None
    confidence: str | None
    reason: str | None
    model: str | None
    error: str | None
    knowledge: list[KnowledgeRef] = Field(default=[], description="参考知识，建议引用的排在前面")
    knowledge_error: str | None = None
    knowledge_note: str | None = Field(default=None, description="没查售后数字人的原因（寒暄、没配置）")
    needs_reply: bool | None = Field(default=None, description="AI 判断是否需要回复")
    auto_dismissed: bool = Field(default=False, description="AI 判为无需回复、自动标记的")
    reopened_by: str | None = None
    fold_note: str | None = Field(default=None, description="AI 把这一轮并到了后面最新一条待回复，理由")
    adoption: Literal["exact", "minor", "major", "unused"] | None = Field(
        default=None, description="采纳情况：原样采纳 / 小改 / 大改 / 未用")
    adoption_score: float | None = None
    reply_kind: str | None = None
    ai_ready: bool | None = None
    ack_content: str | None = None
    acked_at: datetime | None = None
    acked_by: str | None = None
    awaiting_answer: bool = False
    waived_by: str | None = Field(default=None, description="已接住的这一轮谁标了「不用再答复」")
    same_meaning: bool | None = None
    short_reply: str | None = None
    unused_reason: str | None = None
    unused_reason_by: str | None = None
    via_chat: bool = Field(default=False, description="回复是和 AI 对话润色出来的")
    profile: dict | None = Field(default=None, description="生成时带给 AI 的客户档案：{customer, summary}")
    products: list[str] | None = Field(default=None, description="查的是哪个产品的知识：bi 有数 / zs 知数 / ed 数据中台")
    product_source: str | None = Field(
        default=None, description="manual 管理员指定 / group 群名 / ai AI 判断 / all 几个都查 / override 技术支持改的")
    product_reason: str | None = None
    product_corrected_by: str | None = None
    images: list[dict] | None = Field(default=None, description="依据文档里的截图 [{url, section, ref, doc_title, doc_url}]")
    candidate: CandidateBrief | None = None
    ticket_hint: str | None = None
    ticket: TicketReference | None = None
    final_content: str | None
    delivery: str | None
    send_status: SendStatus | None = None
    send_error: str | None = None
    send_agent: str | None = None
    sent_at: datetime | None = None
    note: str | None
    handled_by: str | None
    handled_at: datetime | None
    missed: Literal["rewritten", "own", "transfer", "escalated", "ticket"] | None = Field(
        default=None, description="AI 没答上的原因：大改 / 没用、自己写 / 转给同事求助 / 早期转人工")
    missed_by: str | None = None
    missed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @field_validator("covers", mode="before")
    @classmethod
    def _covers(cls, value, info):
        return value or [info.data["message_id"]]

    @field_validator("knowledge", mode="before")
    @classmethod
    def _cited_first(cls, v):
        return sorted(v or [], key=lambda k: not (k.get("cited") if isinstance(k, dict) else getattr(k, "cited", False)))


class InboxItem(BaseModel):
    message: MessageOut
    suggestion: SuggestionOut | None


class MentionIn(BaseModel):
    """回复里要真正 @ 的一个群成员。回复文字里要有「@名字」。"""

    model_config = ConfigDict(from_attributes=True)

    user_id: str = Field(default="", max_length=128)
    name: str = Field(min_length=1, max_length=128, description="群里显示的名字，和企业微信 @ 列表里的一致")
    kind: str = Field(default="", max_length=16, description="internal / wechat / wecom，同名时发送程序靠它区分")


class AgentMention(MentionIn):
    """交给发送程序的要 @ 的人。"""

    aliases: list[str] = Field(default=[], max_length=10, description=(
        "他在 @ 列表里可能显示的别的名字：这台发送电脑登录的号给他设的备注、他的微信名"))


class AdoptIn(BaseModel):
    agent_id: str | None = Field(default=None, max_length=64)
    content: str | None = Field(default=None, description="修改后的回复；不传则原样采纳 AI 建议")
    send: bool = Field(default=False, description="true：交给电脑端发送程序自动发到群里；false：复制后人工发送")
    via_chat: bool = Field(default=False, description="回复是从和 AI 的对话里填入的")
    mentions: list[MentionIn] = Field(default=[], max_length=20, description="回复里 @ 的群成员（比较采纳情况时去掉）")


class UnusedReasonIn(BaseModel):
    reason: Literal["wrong", "long", "context", "promise", "style", "late", "other"] | None


class HandleIn(BaseModel):
    note: str | None = None


class AdoptOut(BaseModel):
    suggestion: SuggestionOut
    delivery: str = Field(description="manual：需复制后在客户端发送；agent：已加入自动发送队列")
    detail: str = ""


# ---------- 自动发送 ----------


class AgentScanOut(BaseModel):
    kind: Literal["login", "verify", "screen", "not_running"] = Field(
        description="login 要扫码登录；verify 登录着、弹出要扫码确认本人的验证；screen 没登录、画面上没认出二维码；not_running 企业微信没有运行")
    note: str
    seq: int = Field(description="画面编号，换了画面就变；点截图上的按钮要带上，免得点到旧画面上")
    has_image: bool
    width: int
    height: int
    captured_at: datetime
    since: datetime = Field(description="这一次要扫码从什么时候开始")
    qr: list[int] | None = Field(default=None, description="二维码在画面里的位置：左、上、右、下")
    expires_at: datetime | None = Field(default=None, description="验证窗口上的倒计时到点的时间（到点企业微信会自动退出登录）")


class AgentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    agent_id: str
    last_seen: datetime
    wecom_ready: bool
    detail: str | None
    version: str | None
    account_id: str | None = None
    account_name: str | None = None
    account_source: str | None = None
    team_id: uuid.UUID | None = None
    team_name: str | None = None
    takes_groups: bool = False
    label: str
    online: bool
    ready: bool
    created_at: datetime | None = None
    # 企业微信要扫码（被踢下线要重新登录、弹出扫码验证）时发送程序传上来的画面的情况；画面本身只有管理员能看
    scan: AgentScanOut | None = None
    can_scan: bool = Field(default=False, description="发送程序会传扫码画面、会照做工作台的「刷新二维码」等操作")
    holder_id: uuid.UUID | None = Field(default=None, description="这个号的手机在谁手上：要扫码时泡泡也提醒他，他也能看这台的二维码")
    holder_name: str | None = None


class AgentScanIn(BaseModel):
    agent_id: str = Field(min_length=1, max_length=64)
    kind: Literal["none", "login", "verify", "screen", "not_running"]
    note: str = Field(default="", max_length=300)
    image: str | None = Field(default=None, max_length=9_000_000, description="PNG，base64")
    width: int = Field(default=0, ge=0, le=20000)
    height: int = Field(default=0, ge=0, le=20000)
    qr: list[int] | None = Field(default=None, min_length=4, max_length=4)
    seq: int = Field(default=0, ge=0)
    expires_in: int | None = Field(default=None, ge=0, le=3600, description="验证窗口上的倒计时还剩几秒")


class ScanClickIn(BaseModel):
    seq: int = Field(ge=0, description="点的是哪一张画面")
    x: int = Field(ge=0, le=20000)
    y: int = Field(ge=0, le=20000)


class AgentPatch(BaseModel):
    account_id: str | None = Field(default=None, min_length=1, max_length=128)
    team_id: uuid.UUID | None = None
    takes_groups: bool | None = Field(default=None, description="这个号所在的群，新会话分给它所属的组")
    holder_id: uuid.UUID | None = Field(default=None, description="这个号的手机在谁手上（扫码提醒他）；null 清掉")


class RouteIn(BaseModel):
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)
    team_id: uuid.UUID | None = None
    agent_id: str | None = Field(default=None, min_length=1, max_length=64)


class ResendIn(BaseModel):
    agent_id: str | None = Field(default=None, max_length=64)


class EditSentIn(BaseModel):
    """直接改已发出的消息（钉钉「重新编辑」）：改后的文字和里面要 @ 的人。"""
    content: str = Field(min_length=1, max_length=5000)
    mentions: list[MentionIn] = Field(default=[], max_length=20)


class FeishuStatusOut(BaseModel):
    enabled: bool
    ready: bool
    connected: bool
    bot_name: str | None
    detail: str | None
    last_event_at: datetime | None
    allow_chats: list[str] | None
    mode: str | None = Field(default=None, description="listen：长连接实时收；poll：轮询群历史消息（和七鱼并行）；mixed：一个机器人实时、其余轮询")
    mode_note: str | None = Field(default=None, description="收消息方式的一句话说明，给页面直接显示")


class DingTalkStatusOut(BaseModel):
    enabled: bool
    ready: bool
    logged_in: bool
    connected: bool
    account_name: str | None
    corp_name: str | None
    detail: str | None
    last_event_at: datetime | None
    allow_chats: list[str] | None
    receive_chats: list[str] | None = None
    mode: str | None


class PopoStatusOut(BaseModel):
    enabled: bool
    ready: bool
    account_name: str
    detail: str | None
    last_event_at: datetime | None
    p2p_enabled: bool
    receive_groups: Literal["all", "none"] | list[str]
    allow_groups: list[str]


class SendStatusOut(BaseModel):
    enabled: bool = Field(description="服务端是否配置了发送程序口令")
    ready: bool = Field(description="是否有在线且企业微信已登录的发送程序")
    agents: list[AgentOut]
    offline: list[str] = Field(default=[], description="最近几天连过、现在离线的发送电脑叫什么")
    feishu: FeishuStatusOut | None = None
    dingtalk: DingTalkStatusOut | None = None
    popo: PopoStatusOut | None = None


class MemberOut(BaseModel):
    id: str
    name: str
    kind: Literal["internal", "wechat", "wecom", "external", "corp"]
    customer: bool
    last_spoke_at: datetime | None = Field(description="最近一次在这个群里说话的时间")
    duplicate: bool = Field(description="群里还有别人也叫这个名字")
    ambiguous: bool = Field(default=False, description="同名的人里还有同一种来源的：发送程序分不清，分不清时按普通文字发出")
    said: int | None = Field(default=None, description="在这个群里说过几句")
    note: str | None = Field(default=None, description="同名时用来区分的：公司名、备注、微信名")
    account_team: str | None = Field(default=None, description="我方别的组用的企业微信号（如平台-小帆）：用它的组名")


class AgentHeartbeatIn(BaseModel):
    agent_id: str = Field(min_length=1, max_length=64)
    wecom_ready: bool
    detail: str | None = Field(default=None, max_length=1000)
    version: str | None = Field(default=None, max_length=32)


class AgentClaimIn(BaseModel):
    agent_id: str = Field(min_length=1, max_length=64)
    wait: float = Field(default=0, ge=0, le=30, description="没有任务时最多等多少秒再返回；0 表示立刻返回")
    features: list[str] = Field(default=[], max_length=20,
                                description="发送程序会做的事。mentions：能在企业微信里真正 @ 人（旧版本没有）")


class AgentQuote(BaseModel):
    """引用回复：发送程序在聊天里找到这条消息，右键「引用」，再填回复发出。找不到就在回复开头加上 prefix 发出。"""

    sender_name: str
    msg_type: str = Field(description="text / image / file / video / other")
    content: str = Field(description="原消息的文字（文字消息用来认出是哪条）")
    filename: str | None = Field(default=None, description="文件消息的文件名")
    size: int | None = Field(default=None, description="文件多少字节：群里有同名的文件时用来分清")
    attachment: AttachmentOut | None = Field(default=None, description="图片消息的图片（下载下来比对画面）")
    sent_at: datetime
    from_self: bool = Field(default=False, description="引用的是这个号自己发的消息（在聊天右边）")
    prefix: str = Field(description="真引用做不到时加在回复开头的几行")


class AgentTask(BaseModel):
    chat_type: Literal["group", "single"] = "group"
    id: uuid.UUID
    channel: Channel
    group_id: str
    group_name: str
    content: str
    attachments: list[AttachmentOut] = Field(description="先逐个发出附件，再发文字")
    mentions: list[AgentMention] = Field(default=[], description="文字里要真正 @ 的人，按出现的先后")
    quote: AgentQuote | None = Field(default=None, description="文字要引用的群消息（只给会引用的新版发送程序）")
    created_at: datetime
    recent: list[str] = Field(default=[], description="这个群最近几条文字消息（新的在前）：群在发送号里显示成备注时，点开核对用")
    shown_as: list[str] = Field(default=[], description="单聊：好友在企业微信里还可能显示成的名字（备注加备注企业，如「飞-通用技术集团」）")


class AgentRecall(BaseModel):
    """撤回之前发出的这几条：内容、图片文件和发送时一样，按发送时的顺序（先附件后文字）。"""

    chat_type: Literal["group", "single"] = "group"
    id: uuid.UUID
    group_name: str
    content: str
    attachments: list[AttachmentOut]
    mentions: list[MentionIn] = []
    sent_at: datetime | None = Field(description="当初发出的时间")
    deadline: datetime | None = Field(description="企业微信最晚能撤回到什么时候（估的）")
    recent: list[str] = Field(default=[], description="这个群最近几条文字消息（见 AgentTask.recent）")
    shown_as: list[str] = Field(default=[], description="见 AgentTask.shown_as")
    auto_at: list[str] = Field(default=[], description="引用别人的回复，企业微信自动加在最前面的「@名字」里的名字（不带 @）")


class AgentClaimOut(BaseModel):
    task: AgentTask | None
    recall: AgentRecall | None = Field(default=None, description="要撤回的消息（只给会撤回的新版发送程序）")
    retry_after: float = Field(description="没有任务或需要限速时，建议多少秒后再领取")


class AgentRecallResultIn(BaseModel):
    agent_id: str = Field(min_length=1, max_length=64)
    ok: bool = Field(description="这次发出的几条都撤回了")
    error: str | None = Field(default=None, max_length=2000)
    recalled: list[str] = Field(default=[], max_length=50, description="撤回了的部分，如「文字」「图片「a.png」」")
    reason: str | None = Field(default=None, max_length=32, description="expired / not_found / group_not_found")


class AgentResultIn(BaseModel):
    agent_id: str = Field(min_length=1, max_length=64)
    ok: bool
    nothing_sent: bool = False
    reason: str | None = Field(default=None, max_length=32)
    error: str | None = Field(default=None, max_length=2000)
    warning: str | None = Field(default=None, max_length=2000, description="发出去了，但有没做到的（如有人没 @ 上）")
    quote_mode: Literal["native", "text"] | None = Field(
        default=None, description="引用回复实际怎么发的：native 在企业微信里点了「引用」/ text 在开头写明引用的话")


# ---------- 群聊记录 ----------


class StaffBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class HandlerOut(BaseModel):
    id: uuid.UUID
    name: str
    team_id: uuid.UUID | None = Field(default=None, description="这个人负责哪个组那一份")
    team_name: str | None = None
    side: Literal["support", "ops"] | None = None
    assigned_at: datetime
    assist: bool = Field(default=False, description="被点名请来协助的，不负责哪个组那一份")
    slot_owner: StaffBrief | None = Field(
        default=None, description="这一份的负责人（这个组在这个群的负责人），只给看的人自己那一行填，页面写「替某某处理」用")


class TeamBrief(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str


class SingleChatOut(BaseModel):
    account_id: str
    account_name: str
    contact_name: str
    corp_name: str | None = None
    contact_type: Literal["wechat", "wecom", "popo"]


class GroupStarIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)
    starred: bool = Field(strict=True)


class GroupOut(BaseModel):
    unread_transfer: uuid.UUID | None = None
    starred: bool = False
    single: SingleChatOut | None = None
    channel: Channel
    group_id: str
    group_name: str | None
    is_external_group: bool
    last_message_at: datetime
    last_content: str
    message_count: int
    pending_count: int = Field(description="待处理数：客户发来、我方还没回的消息条数（我方一回话就清零），加上没发出去的回复")
    owner: StaffBrief | None = Field(default=None, description="群负责人")
    mixed: bool = Field(default=False, description="混合群（有数/知数和数据中台都有），可以按产品线分别设负责人")
    line_owners: dict[str, StaffBrief | None] = Field(default={}, description="混合群按产品线的负责人 {bi, ed}")
    handlers: list[HandlerOut] = Field(default_factory=list, description="按接手先后排列的处理人")
    conversation_open: bool = Field(default=False, description="有进行中的会话")
    ended_at: datetime | None = Field(default=None, description="没有进行中的会话时：最近一次会话什么时候结束的")
    ended_by: str | None = Field(default=None, description="没有进行中的会话时：最近一次会话谁结束的")
    started_by: str | None = Field(default=None, description="进行中的会话是技术支持主动发起的：谁发起的")


class DirectoryGroupOut(BaseModel):
    """发起会话时选群：工作台里所有的群（不只分给自己的），和发送号里还没聊过的企业微信好友。"""

    single: SingleChatOut | None = None
    channel: Channel
    group_id: str
    group_name: str | None
    is_external_group: bool
    last_message_at: datetime | None = Field(default=None, description="还没聊过的好友为空")
    friend_since: datetime | None = Field(default=None, description="还没在工作台聊过的企业微信好友：什么时候加的好友")
    name_clash: bool = Field(default=False, description="同一个号里有别的好友显示成同一个名字，工作台没法自动发")
    customer: str | None = Field(default=None, description="单聊、好友：对上的客户简称")
    customer_candidates: list[str] = Field(default_factory=list, description="单聊、好友：像好几家客户时的候选")
    friend_groups: list[str] = Field(default_factory=list, description="好友：在哪些企业微信群里（群名，最近有消息的在前）")
    owner: StaffBrief | None = None
    handlers: list[HandlerOut] = Field(default_factory=list)
    conversation_open: bool = False
    ended_at: datetime | None = None
    ended_by: str | None = None


class TakeoverOut(BaseModel):
    """「我来接」：谁什么时候把会话从谁手里接过来（聊天记录里显示一条分隔线）。"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    by_name: str
    from_name: str
    at: datetime


class TakeOverResult(BaseModel):
    previous: StaffBrief | None = Field(default=None, description="原来处理的人；本来就是自己的或还没分给人的为空")


class ConversationStartOut(BaseModel):
    """一次主动发起的会话（发起会话接口也返回它；接手等着分配的会话时 started_by 为空）。"""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    started_by: str | None
    started_at: datetime = Field(validation_alias="opened_at")


class QuoteOut(BaseModel):
    """引用回复引用的那条群消息。"""

    message_id: uuid.UUID
    sender_name: str
    summary: str
    msg_type: str


class SendTaskOut(BaseModel):
    partially_sent: bool = False
    agent_id: str | None = None
    assigned_agent: str | None = None
    agent_label: str | None = None
    handoff: str | None = None
    id: uuid.UUID
    suggestion_id: uuid.UUID | None
    content: str
    attachments: list[AttachmentOut]
    mentions: list[MentionIn] = []
    status: SendStatus
    error: str | None
    warning: str | None = None
    created_by: str | None
    created_at: datetime
    finished_at: datetime | None
    # 撤回：queued / recalling / recalled / partial / failed；recall_until 之前（发出后企业微信允许的时间内）能点撤回
    recall_status: str | None = None
    recall_error: str | None = None
    recall_by: str | None = None
    recall_until: datetime | None = None
    # 已发出的这条在聊天记录（会话存档）里对应的消息；landed=文字和每张图、每个文件都对上了
    message_ids: list[uuid.UUID] = []
    landed: bool = False
    archived_file_indexes: list[int] = Field(default_factory=list, description="企微存档已匹配的文件下标，从 0 开始")
    quote: QuoteOut | None = Field(default=None, description="引用回复的那条群消息")
    quote_mode: str | None = Field(default=None, description="native 渠道里的真引用 / text 在开头写明引用的话；还没发出时为空")
    can_edit: bool = Field(default=False, description="能在渠道里直接改这条（钉钉、飞书的文字消息）")
    edited_at: datetime | None = None
    edited_by: str | None = None
    own_account: bool = Field(default=False, description="排给的是看的人自己组用的号（会话页放右边）；只在会话页的 outbox 里有")


class ConversationEndOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    ended_by: str | None
    ended_at: datetime | None = Field(default=None, description="为空表示只有自己这边结束，还有同事在处理")
    closed_count: int = Field(default=0, description="随会话结束的未回复客户消息数")
    handed_to: str | None = Field(default=None, description="自己这边结束后，接着处理的同事姓名，用「、」隔开")


class ConversationJoinOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    staff_name: str
    by_name: str | None
    kind: str
    side: str
    team_name: str | None = None
    from_name: str | None
    reason: str | None
    at: datetime


class DutyPairOut(BaseModel):
    support: StaffBrief
    ops: StaffBrief


class AssistIn(BaseModel):
    """点名请一位同事协助"""
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)
    staff_id: uuid.UUID


class InviteIn(BaseModel):
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)
    side: Literal["support", "ops"] | None = None
    team_id: uuid.UUID | None = None
    staff_id: uuid.UUID | None = None

    @model_validator(mode="after")
    def _one_team(self):
        if (self.side is None) == (self.team_id is None):
            raise ValueError("请选择一个组或一种分工")
        return self


class ConversationOut(BaseModel):
    unread_transfer: uuid.UUID | None = None
    duty_pair: DutyPairOut | None = None
    handler_teams: list[TeamBrief] = Field(default_factory=list)
    joins: list[ConversationJoinOut] = Field(default_factory=list)
    single: SingleChatOut | None = None
    items: list[InboxItem] = Field(description="按时间从早到晚")
    has_more_before: bool
    has_more_after: bool
    outbox: list[SendTaskOut] = Field(default=[], description="工作台发出的消息：排队、发送中、失败的，刚发出的，及 24 小时内发出、已在聊天记录里认出来的（landed，显示在那条消息下，能撤回）")
    ends: list[ConversationEndOut] = Field(default=[], description="这个群最近的会话结束记录，按时间从早到晚")
    starts: list[ConversationStartOut] = Field(default=[], description="这个群最近几次主动发起的会话，按时间从早到晚")
    takeovers: list[TakeoverOut] = Field(default=[], description="这个群最近几次「我来接」，按时间从早到晚")
    owner: StaffBrief | None = Field(default=None, description="群负责人")
    mixed: bool = Field(default=False, description="混合群（有数/知数和数据中台都有），可以按产品线分别设负责人")
    line_owners: dict[str, StaffBrief | None] = Field(default={}, description="混合群按产品线的负责人 {bi, ed}")
    handlers: list[HandlerOut] = Field(default_factory=list, description="按接手先后排列的处理人")
    conversation_open: bool = Field(default=False, description="有进行中的会话")
    started_by: str | None = Field(default=None, description="进行中的会话是技术支持主动发起的：谁发起的")


class SenderOption(BaseModel):
    """群里说过话的人（查找聊天记录时按人筛）。"""

    sender_id: str
    name: str
    count: int = Field(description="在这个群里发过几条")


class ConversationSearchOut(BaseModel):
    hits: list[MessageOut] = Field(description="查到的消息，从新到旧")
    has_more: bool = Field(description="还有更早的没列出来（缩小范围再查）")
    senders: list[SenderOption] = Field(default=[], description="群里说过话的人，最近说过话的在前")


class LineOwnerIn(BaseModel):
    channel: Channel
    group_id: str = Field(max_length=128)
    line: Literal["bi", "ed"]
    owner_id: uuid.UUID | None = Field(default=None, description="为空表示取消，回到用群负责人")


class OwnerIn(BaseModel):
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)
    owner_id: uuid.UUID | None = Field(description="为空表示取消负责人")


ProductCode = Literal["bi", "zs", "ed"]


class ProductIn(BaseModel):
    products: list[ProductCode] = Field(min_length=1, max_length=3)


class GroupProductIn(BaseModel):
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)
    products: list[ProductCode] | None = Field(default=None, max_length=3, description="为空表示取消指定，按群名或 AI 判断")


class GroupProductOut(BaseModel):
    channel: Channel
    group_id: str
    group_name: str | None
    by_name: list[str] = Field(description="群名里带的产品标记")
    manual: list[str] | None = Field(description="管理员指定的产品")
    effective: str = Field(description="现在怎么定：manual 指定 / group 按群名 / ai 每轮由 AI 判断")
    needs_setting: bool = Field(description="群名一个产品都不带，建议指定")
    recommend: list[str] = Field(description="推荐指定的产品")
    recommend_basis: str = ""
    ai_stats: dict[str, int] = Field(default={}, description="近 30 天 AI 判断的产品次数")
    owner: str | None = None
    owner_team: str | None = None
    customer: str | None = None
    last_message_at: datetime | None = None
    updated_by: str | None = None


class AssignIn(BaseModel):
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)
    staff_id: uuid.UUID
    from_staff_id: uuid.UUID | None = Field(default=None, description="转走谁负责的那一份")


class EndIn(BaseModel):
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)


class GroupNameIn(BaseModel):
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)
    name: str = Field(max_length=256, description="和群在企业微信客户端里显示的名字一致")

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("群名不能为空")
        return v


class GroupNameOut(BaseModel):
    channel: Channel
    group_id: str
    name: str
    duplicate: bool = Field(description="还有别的群也叫这个名字（这些群不能自动发送）")


class SendIn(BaseModel):
    agent_id: str | None = Field(default=None, max_length=64)
    channel: Channel
    group_id: str = Field(max_length=128)
    content: str = ""
    attachment_ids: list[uuid.UUID] = Field(default=[], max_length=9)
    suggestion_id: uuid.UUID | None = Field(default=None, description="回复的是哪条 AI 建议，发送后该建议记为已采纳")
    via_chat: bool = Field(default=False, description="回复是从和 AI 的对话里填入的")
    mentions: list[MentionIn] = Field(default=[], max_length=20,
                                      description="文字里要真正 @ 的群成员，按在文字里出现的先后（文字里写「@名字」）")
    quote_message_id: uuid.UUID | None = Field(default=None, description="引用回复：引用这个群里的哪条消息")
    retry: bool = Field(default=False, description="页面自动重发：上一次点发送碰上后台换版重启、没收到回执。"
                                                   "上一次其实已收下的就不再建一条")


# ---------- 登录、成员 ----------


class AuthState(BaseModel):
    needs_setup: bool = Field(description="还没有任何账号，要先设管理员")
    sso_enabled: bool = Field(default=False, description="配好了公司单点登录，登录页显示「用网易账号登录」")
    sso_login_url: str | None = Field(default=None, description="「用网易账号登录」按钮的地址（和登记的回调地址同一个网址）")
    sso_logout_url: str | None = Field(default=None, description="退出工作台后要跳去退出公司登录的地址")
    password_login: bool = Field(default=True, description="能用工作台账号密码登录；配了单点登录后只在应急时打开")


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


def _password_ok(v: str) -> str:
    if len(v) < 8:
        raise ValueError("密码至少 8 位")
    return v


def _strip_required(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("不能为空")
    return v


class SetupIn(BaseModel):
    """第一次使用：设管理员账号。"""

    name: str = Field(max_length=32)
    username: str = Field(max_length=64)
    password: str = Field(max_length=128)

    _name = field_validator("name", "username")(_strip_required)
    _pw = field_validator("password")(_password_ok)


class TeamIn(BaseModel):
    name: str = Field(max_length=32)
    _name = field_validator("name")(_strip_required)


class TeamOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    lead_id: uuid.UUID | None = None
    lead_name: str | None = None
    ops_for_team_id: uuid.UUID | None = None
    ops_for_team_name: str | None = None
    popo_owner_id: uuid.UUID | None = None
    popo_owner_name: str | None = None
    line: str | None = Field(default=None, description="对应的产品线 bi、ed；运维、开发这类组没有，不能设泡泡负责人")
    is_dev: bool = False  # 「开发」组：不接群，选组长、运维搭档、发送号的组时不列出


class TeamPatch(BaseModel):
    lead_id: uuid.UUID | None = None
    ops_for_team_id: uuid.UUID | None = None
    popo_owner_id: uuid.UUID | None = Field(default=None, description="泡泡（内部问题）负责人，只有对应产品线的技术支持组能设")


class StaffOut(BaseModel):
    id: uuid.UUID
    name: str
    username: str
    email: str | None = None
    role: Role
    team: TeamOut | None
    active: bool
    status: StaffStatus
    online: bool = Field(description="设成在线，并且最近打开着工作台")
    last_seen: datetime | None
    open_count: int = Field(default=0, description="手上进行中的会话数")
    on_duty: bool = Field(default=False, description="今天在值班排班上（技术支持班或运维班）")
    has_password: bool = Field(default=True, description="设过密码；批量导入的成员要管理员设了密码才能登录")
    sso_subject: str | None = Field(default=None, description="绑定的公司账号（邮箱前缀），绑定后能用网易账号登录")


def _staff_email(value):
    """成员邮箱：公司邮箱、外包邮箱都行，只查格式（提 EP、泡泡通知都用它）。"""
    value = (value or "").strip()
    if value and not popo.EMAIL.fullmatch(value):
        raise ValueError("邮箱格式不正确，要写完整邮箱，如 zhangsan@corp.netease.com；外包同事写外包邮箱")
    return value or None


class StaffIn(BaseModel):
    name: str = Field(max_length=32)
    username: str = Field(max_length=64)
    password: str | None = Field(default=None, max_length=128, description="初始密码；只用网易账号登录时不填")
    role: Role = Role.SUPPORT
    team_id: uuid.UUID | None = None
    email: str | None = Field(default=None, max_length=128)

    _email = field_validator("email")(_staff_email)

    _name = field_validator("name", "username")(_strip_required)

    @field_validator("password")
    @classmethod
    def _pw(cls, v: str | None) -> str | None:
        return _password_ok(v) if v else None


class StaffPatch(BaseModel):
    """管理员改成员：只传要改的字段。"""

    name: str | None = Field(default=None, max_length=32)
    role: Role | None = None
    team_id: uuid.UUID | None = None
    clear_team: bool = Field(default=False, description="设为不分组")
    active: bool | None = None
    password: str | None = Field(default=None, max_length=128, description="重设密码")
    email: str | None = Field(default=None, max_length=128)

    _email = field_validator("email")(_staff_email)

    @field_validator("name")
    @classmethod
    def _name(cls, v: str | None) -> str | None:
        return None if v is None else _strip_required(v)

    @field_validator("password")
    @classmethod
    def _pw(cls, v: str | None) -> str | None:
        return None if v is None else _password_ok(v)


class StatusIn(BaseModel):
    status: StaffStatus


class PasswordIn(BaseModel):
    old_password: str = Field(max_length=128)
    new_password: str = Field(max_length=128)

    _pw = field_validator("new_password")(_password_ok)


# ---------- 和 AI 对话润色 ----------


class ChatIn(BaseModel):
    content: str = Field(min_length=1, max_length=2000, description="技术支持的方案、要点或修改意见")

    @field_validator("content")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("内容不能为空")
        return v


class ChatTurnOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    role: Literal["staff", "ai"]
    content: str
    note: str | None = None
    operator: str | None = None
    created_at: datetime


# ---------- 候选知识 ----------

Branch = Literal["有数", "知数", "数据中台", "通用"]
Kind = Literal["how_to", "fact", "troubleshoot", "not_supported"]


class CandidateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    suggestion_id: uuid.UUID | None
    ticket_id: uuid.UUID | None = None
    ticket_number: str | None = None
    status: CandidateStatus
    title: str
    question: str
    answer: str
    branch: str
    kind: str
    module: str
    reason: str | None
    customer_question: str
    customer_reply: str
    ai_suggestion: str | None
    group_name: str | None
    author: str | None
    confirmed_by: str | None
    confirmed_at: datetime | None
    reviewer: str | None
    reviewed_at: datetime | None
    review_note: str | None
    updated_by: str | None
    card_id: str | None
    synced_version: str | None
    synced_status: str | None
    synced_at: datetime | None
    created_at: datetime
    # 分级审核
    auto_state: str | None = Field(default=None, description="unchecked / observing / auto / manual / duplicate")
    auto_flags: list[str] | None = Field(default=None, description="转人工的原因代码")
    auto_note: str | None = None
    auto_related: dict | None = Field(default=None, description="冲突或重复的已有知识 {kind, id, title, answer, relation}")
    auto_due_at: datetime | None = None
    assignee: str | None = Field(default=None, description="分给谁审核：转给的人 > 回复的技术支持 > 来源群（按产品线）的负责人")
    assignee_id: uuid.UUID | None = None
    review_assigned_by: str | None = Field(default=None, description="谁转给现在这位审核的")
    review_assigned_at: datetime | None = None
    # 回到会话里的那条消息
    channel: Channel | None = None
    group_id: str | None = None
    message_id: uuid.UUID | None = None


class CandidateEdit(BaseModel):
    """确认或审核时可以改的问答内容；不传的字段保持不变。"""

    title: str | None = Field(default=None, max_length=256)
    question: str | None = Field(default=None, max_length=2000)
    answer: str | None = Field(default=None, max_length=8000)
    branch: Branch | None = None
    kind: Kind | None = None
    module: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=1000, description="审核意见")


class ReviewAssignIn(BaseModel):
    """转给别人审核。"""

    staff_id: uuid.UUID


class GapOut(BaseModel):
    """待补知识：AI 没答上的一轮客户问题。"""

    suggestion_id: uuid.UUID
    message_id: uuid.UUID
    channel: Channel
    group_id: str
    group_name: str | None
    customer_text: str = Field(description="这一轮客户的原话")
    question: str | None = Field(description="AI 结合上下文补全的问题")
    ai_suggestion: str | None
    can_answer: bool | None
    ai_reason: str | None
    reply_kind: str | None = None
    same_meaning: bool | None = None
    unused_reason: str | None = None
    short_reply: str | None = None
    confidence: str | None = None
    knowledge_found: int = Field(description="查到的参考知识条数")
    knowledge_cited: int = Field(description="建议实际引用的条数")
    knowledge_problem: str | None = Field(description="知识库没查成或没查的原因")
    status: SuggestionStatus
    final_content: str | None
    handled_by: str | None
    note: str | None
    missed: Literal["rewritten", "own", "transfer", "escalated", "ticket"]
    missed_by: str | None
    missed_at: datetime
    candidate: CandidateBrief | None
    state: Literal["todo", "filled", "skipped"] = Field(
        description="todo 待补 / filled 已补上（整理的知识审核通过）/ skipped 不用补（个案、无需回复）")


class GapsOut(BaseModel):
    items: list[GapOut]
    counts: dict[str, int] = Field(description="各状态的条数：todo / filled / skipped")


class CandidateCounts(BaseModel):
    mine: int = Field(description="AI 建议沉淀、等我（当前登录的人）确认的")
    pending: int = Field(description="分给我审核的")
    bi_direct: int | None = None
    bi_unassigned: int | None = None
    pending_oldest_at: datetime | None = None
    pending_overdue: bool = False
    by_status: dict[str, int]
    observing: int = Field(default=0, description="观察中、等自动收录的")
    auto: int = Field(default=0, description="AI 自动收录、在用的")


class CardsOut(BaseModel):
    """写入售后数字人的 BI 纠错卡（审核通过的，和通过后又停用的）。"""

    cards: list[dict]
    unsynced: int = Field(description="还没写入或有变化、待同步的张数")


class CardsSyncedIn(BaseModel):
    version: str = Field(min_length=1, max_length=64, description="写入的卡库文件版本")
    card_ids: list[str]


# ---------- 采纳统计 ----------


class AdoptionRow(BaseModel):
    operator: str = Field(description="处理人；AI 自动标记的为「AI」，早期没登录时没填名字的为「未填写」")
    replied: int = Field(description="发出的回复（回复了客户消息的）")
    answers: int
    adopted: int
    ack: int
    hold: int
    ask: int
    late: int
    exact: int
    minor: int
    major: int
    unused: int
    via_chat: int = Field(description="其中经 AI 对话润色的")
    missed: int = Field(description="AI 没答上（大改、没用 AI 建议自己写、转给同事求助）")
    dismissed: int = Field(description="标为无需回复")
    knowledge_submitted: int = Field(description="确认加入候选知识的")
    knowledge_approved: int = Field(description="自己的回复整理成的知识审核通过的")
    reviews: int = Field(description="审核过的候选知识")


class AdoptionWeek(BaseModel):
    week: str = Field(description="这周周一，YYYY-MM-DD（北京时间）")
    total: AdoptionRow
    people: list[AdoptionRow]


class AdoptionStats(BaseModel):
    weeks: list[AdoptionWeek] = Field(description="从近到远")


# ---------- 回复建议评测 ----------


class EvalSetOut(BaseModel):
    name: str
    total: int
    areas: dict[str, int]
    kinds: dict[str, int]
    updated_at: datetime | None
    reviewing: int = 0  # 标了待复核、暂不参与评测的题
    version: int | None = None
    rolling: bool = False
    caps: dict[str, int] | None = None
    last_refresh_at: datetime | None = None
    schedule: dict | None = None
    sources: dict[str, int] = {}


class EvalImportResult(BaseModel):
    name: str
    added: int
    updated: int
    retired: int
    reviewing: int = 0


class EvalStartIn(BaseModel):
    set_name: str = Field(min_length=1, max_length=32)
    areas: list[str] | None = None  # 只跑哪几块；不传跑全部
    note: str | None = Field(default=None, max_length=500)


class EvalBucket(BaseModel):
    area: str
    kind: str | None = None
    total: int
    done: int
    passed: int
    errors: int
    unjudged: int
    retrieval_total: int
    retrieval_hit: int
    verdicts: dict[str, int]


class EvalRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    set_name: str
    set_version: int | None = None
    areas: list[str] | None
    status: str
    total: int
    done: int = 0
    started_by: str | None
    started_at: datetime
    finished_at: datetime | None
    model: str | None
    note: str | None
    summary: list[EvalBucket] = []  # 按块


class EvalCompare(BaseModel):
    run_id: uuid.UUID
    started_at: datetime
    summary: list[EvalBucket]
    better: int  # 上一轮没通过、这一轮通过的
    worse: int  # 上一轮通过、这一轮没通过的


class EvalRunDetail(EvalRunOut):
    kinds: list[EvalBucket] = []  # 按块 × 题型
    previous: EvalCompare | None = None


class EvalResultOut(BaseModel):
    understood_question: str | None = None
    case_id: uuid.UUID
    code: str
    source: str = "import"
    added_at: datetime | None = None
    kind: str
    area: str
    branch: str
    question: str
    context: str
    expected: str
    must_not: str
    reference: str
    expect_reply: bool | None
    data: dict | None
    done: bool
    error: str | None = None
    reply: str | None = None
    can_answer: bool | None = None
    confidence: str | None = None
    needs_reply: bool | None = None
    reason: str | None = None
    knowledge: list[dict] | None = None
    knowledge_error: str | None = None
    retrieval_rank: int | None = None
    has_expected_docs: bool
    verdict: str | None = None
    verdict_reason: str | None = None
    passed: bool | None = None
    previous_passed: bool | None = None  # 上一轮这道题过没过；上一轮没跑这道题为空
    seconds: float | None = None


# ---- 客户档案 ----


def _strip_text(v: str) -> str:
    v = v.strip()
    if not v:
        raise ValueError("内容不能为空")
    return v


class CustomerEnvInstance(BaseModel):
    env: str = Field(description="生产、测试，或运维门户里起的环境名")
    version: str | None = None
    confirmed_at: str | None = Field(default=None, description="运维门户里确认版本的日期")


class CustomerEnv(BaseModel):
    product: str = Field(description="有数BI / 知数 / 指标平台 / 数据中台")
    tech_support: str | None = None
    ops_support: str | None = None
    tech_source: str | None = Field(default=None, description="技术支持来自哪里：任务表 / 运维门户")
    ops_source: str | None = Field(default=None, description="运维来自哪里：任务表 / 运维门户")
    instances: list[CustomerEnvInstance] = []


class CustomerMaintenance(BaseModel):
    line: str = Field(description="BI / BD")
    label: str = Field(description="有数BI / 数据中台")
    status: str | None = Field(default=None, description="在保 / 半过期 / 过期 / 流失 / 交付")
    structure: str | None = Field(default=None, description="如 1在保+2过期")
    next_expire: str | None = None
    expire: str | None = None
    source: str | None = Field(default=None, description="来自哪里：任务表 / 维保总览")


class CustomerProfileOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    name: str
    companies: list[str] = Field(default=[], description="签约公司")
    level: str | None = None
    industry: str | None = None
    sales: str | None = None
    purchased: list[str] = []
    business_status: str | None = None
    maintenance: list[CustomerMaintenance] = []
    environments: list[CustomerEnv] = []
    cluster_type: str | None = None
    synced_at: datetime

    @field_validator("companies", "purchased", "maintenance", "environments", mode="before")
    @classmethod
    def _none_as_empty(cls, v):
        return v or []


class CustomerNoteOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    kind: Literal["note", "error"]
    content: str
    author: str
    author_id: uuid.UUID | None
    created_at: datetime
    updated_at: datetime


class ServiceRecordOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    served_on: str
    category: str | None
    description: str | None
    solution: str | None
    resolved: int | None = Field(description="0 待跟进 / 1 已解决 / 2 部分解决 / 空 未评定")
    staff_name: str | None


class CustomerLinkOut(BaseModel):
    customer: str | None = None
    source: str | None = Field(default=None, description="bind 售后系统群绑定 / tasks 任务表群对照 / manual 人工选")
    candidates: list[str] = []
    updated_by: str | None = None


class CustomerSyncOut(BaseModel):
    configured: bool
    synced_at: datetime | None = None
    error: str | None = None
    maintenance_updated_on: str | None = Field(default=None, description="售后系统维保总览最后一次计算的日期")


class CustomerCardOut(BaseModel):
    contact: SingleChatOut | None = None
    group_name: str | None = None
    link: CustomerLinkOut
    profile: CustomerProfileOut | None = None
    alerts: list[str] = Field(default=[], description="只给内部看的提醒，如这个群对应产品线的维保已过期")
    notes: list[CustomerNoteOut] = []
    records: list[ServiceRecordOut] = Field(default=[], description="这个群最近的服务记录")
    record_total: int = 0
    sync: CustomerSyncOut


class CustomerBrief(BaseModel):
    name: str
    companies: list[str] = []


class CustomerLinkIn(BaseModel):
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)
    customer: str | None = Field(default=None, max_length=100, description="客户简称；为空表示这个群不对应任何客户")


class CustomerNoteIn(BaseModel):
    channel: Channel
    group_id: str = Field(min_length=1, max_length=128)
    kind: Literal["note", "error"] = "note"
    content: str = Field(max_length=1000)

    @field_validator("content")
    @classmethod
    def _strip(cls, v: str) -> str:
        return _strip_text(v)


class CustomerNoteEdit(BaseModel):
    content: str = Field(max_length=1000)

    @field_validator("content")
    @classmethod
    def _strip(cls, v: str) -> str:
        return _strip_text(v)


class ColleagueAccountOut(BaseModel):
    """同事的个人微信：名单上的账号按我方处理；is_colleague=False 是管理员认定不是同事的。"""

    model_config = ConfigDict(from_attributes=True)

    channel: Channel
    sender_id: str
    name: str
    added_by: str | None
    created_at: datetime
    is_colleague: bool = True
    source: str = Field(default="manual", description="manual 人工标的 / auto 自动认出的")
    reason: str | None = Field(default=None, description="自动认出的依据")


class ColleagueAccountIn(BaseModel):
    channel: Channel = Channel.WECOM
    sender_id: str = Field(min_length=1, max_length=128)
    name: str = Field(default="", max_length=128)


class ColleagueAdded(BaseModel):
    account: ColleagueAccountOut
    closed: int = Field(description="随加入名单结束的、以前当成客户消息生成的未处理建议条数")


class ColleagueCandidate(BaseModel):
    """可能是同事的外部账号，等管理员确认。"""

    channel: Channel
    sender_id: str
    name: str
    groups: int = Field(description="在几个客户群里说过话")
    customers: int = Field(default=0, description="这些群是几家客户的")
    messages: int
    last_at: datetime | None
    reason: str


# ---------- 公司单点登录 ----------


class SsoAccountOut(BaseModel):
    subject: str = Field(description="公司账号（邮箱前缀）")
    fullname: str | None
    email: str | None
    staff_id: uuid.UUID | None = Field(description="绑定的成员；为空表示登录过、还没绑定")
    staff_name: str | None
    suggested_staff_id: uuid.UUID | None = Field(default=None, description="没绑定时，姓名一样、还没绑定公司账号的成员")
    last_login_at: datetime | None


class SsoBindIn(BaseModel):
    staff_id: uuid.UUID | None = Field(description="绑定到哪个成员；null 表示解除绑定")
