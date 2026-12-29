"""工单接口的输入和模型输出结构。"""
import uuid
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from app.models import Channel

Kind = Literal["follow_up", "rd_support", "suggestion"]
Priority = Literal["P0", "P1", "P2"]
Source = Literal["conversation", "suggestion", "end", "manual"]


class PrefillIn(BaseModel):
    channel: Channel | None = None
    group_id: str | None = None
    suggestion_id: uuid.UUID | None = None
    message_ids: list[uuid.UUID] = Field(default_factory=list)
    text: str = ""
    attachment_ids: list[uuid.UUID] = Field(default_factory=list)
    kind: Kind | None = None
    source: Source | None = Field(default=None, description="从哪建的单；不传按带的内容推断。负责人按它算，和建单时一致")


class TicketPrefill(BaseModel):
    title: str = ""
    kind: Kind = "follow_up"
    priority: Priority = "P2"
    priority_reason: str = ""
    product: str = ""
    module: str = ""
    category: str = ""
    customer: str = ""
    customer_version: str = ""
    environment: str = "生产"
    body: str = ""
    receipt: str = ""
    related_attachments: list[int] = Field(
        default_factory=list,
        description="「附件识别」里和这张工单的问题直接相关的附件序号（报错截图、配置页、数据对比、日志等），最多 6 个；"
                    "表情、闲聊、别的问题的、重复的都不要")


class TicketCreate(BaseModel):
    title: str = Field(max_length=256)
    kind: Kind = "follow_up"
    priority: Priority = "P2"
    product: str = Field(default="", max_length=16)
    module: str = Field(default="", max_length=64)
    category: str = Field(default="", max_length=32)
    customer: str = Field(default="", max_length=128)
    customer_version: str = Field(default="", max_length=64)
    environment: str = Field(default="生产", max_length=16)
    body: str = ""
    source: Source = "manual"
    channel: Channel | None = None
    group_id: str | None = Field(default=None, max_length=128)
    source_suggestion_id: uuid.UUID | None = None
    source_message_ids: list[uuid.UUID] = Field(default_factory=list)
    attachment_ids: list[uuid.UUID] = Field(default_factory=list)
    # 弹窗里去掉的聊天里自动带进来的图：建单后不列进截图和文件、不随 EP 上传
    hidden_attachment_ids: list[uuid.UUID] = Field(default_factory=list, max_length=200)
    assignee_id: uuid.UUID | None = None
    link_to: uuid.UUID | None = None

    @field_validator("title")
    @classmethod
    def title_required(cls, value):
        value = value.strip()
        if not value:
            raise ValueError("标题不能为空")
        return value


class TicketPatch(BaseModel):
    title: str | None = Field(default=None, max_length=256)
    kind: Kind | None = None
    priority: Priority | None = None
    product: str | None = Field(default=None, max_length=16)
    module: str | None = Field(default=None, max_length=64)
    category: str | None = Field(default=None, max_length=32)
    customer: str | None = Field(default=None, max_length=128)
    customer_version: str | None = Field(default=None, max_length=64)
    environment: str | None = Field(default=None, max_length=16)
    body: str | None = None

    @field_validator("title")
    @classmethod
    def title_required(cls, value):
        if value is not None and not value.strip():
            raise ValueError("标题不能为空")
        return value.strip() if value is not None else None


class StatusIn(BaseModel):
    to: Literal["doing", "wait_customer", "wait_rd", "to_reply", "closed"]
    note: str = ""
    close_reason: Literal["manual", "duplicate", "mistake"] | None = None
    merged_into: str | None = None


class TransferIn(BaseModel):
    to_staff_id: uuid.UUID
    reason: str = ""


class BatchTransferIn(TransferIn):
    ticket_ids: list[uuid.UUID]


class CollaboratorIn(BaseModel):
    staff_id: uuid.UUID


class CommentIn(BaseModel):
    text: str
    mention_ids: list[uuid.UUID] = Field(default_factory=list)


class EPIn(BaseModel):
    ep_number: str
    ep_status: str | None = Field(default=None, max_length=16)
    rd_contact: str | None = Field(default=None, max_length=128, description="研发接口人的泡泡账号（公司邮箱）；填了就让泡泡机器人给他发卡片")


class NotifyRdIn(BaseModel):
    rd_contact: str = Field(min_length=1, max_length=128)


class AttachIn(BaseModel):
    attachment_ids: list[uuid.UUID] = Field(min_length=1, max_length=20)


class SolveIn(BaseModel):
    solution: str
    replied_customer: bool


class TicketKnowledge(BaseModel):
    general: bool
    reason: str = ""
    title: str = ""
    question: str = ""
    answer: str = ""
    branch: str = "通用"
    kind: str = "troubleshoot"
    module: str = ""


class SolutionDraft(BaseModel):
    solution: str = Field(description="必填字符串，完整结案方案写在同一个字符串内，不拆成对象或数组")


class ReplyDraft(BaseModel):
    reply: str


class ModuleGuess(BaseModel):
    module: str = ""


class EPLinkIn(BaseModel):
    revision: str = Field(min_length=1, max_length=64)
    kind: Literal["Feature", "Feedback"]
    id: int = Field(gt=0, lt=10**15, strict=True)
    name: str = Field(min_length=1, max_length=1024)


class EPSubmitIn(BaseModel):
    revision: str | None = Field(default=None, max_length=64)
    project_id: int | None = Field(default=None, gt=0, strict=True)
    dismissed_matches: list[str] = Field(default_factory=list, max_length=300)
    module_id: int | None = None
    handler_email: str = ""
    customer_id: int | None = None
    customer_label: str = ""
    version_id: int | None = None
    version_text: str | None = None
    extras: dict[int, int] = Field(default_factory=dict, description="EP 别的必填下拉（如数据中台的严重程度）：字段 id → 选项 id")
    # 按样板提的产品（数据中台）才用下面几项
    sub_product_id: int | None = Field(default=None, description="改提到别的子产品；不填用默认")
    sections: dict[str, str] = Field(default_factory=dict, description="样板三段：version 版本 / summary 问题概要 / detail 问题详情")
    submit_email: str = Field(default="", max_length=128, description="报告人，不填是自己")
    module_confirmed: bool = Field(default=False, description="AI 猜的处理模块，人点过确认")
    notify: bool = True
    ignore_duplicates: bool = False
