// 内部工单的接口和类型（后端见 backend/app/api/tickets.py）
import { call, post, type Channel, type SenderKind, type StaffBrief } from "../api";
import { afterChat } from "../chatFirst";

export type TicketStatus = "new" | "doing" | "wait_customer" | "wait_rd" | "to_reply" | "solved" | "closed";
export const STATUS_LABEL: Record<TicketStatus, string> = {
  new: "待受理",
  doing: "处理中",
  wait_customer: "等客户",
  wait_rd: "等研发",
  to_reply: "待回复客户",
  solved: "已解决",
  closed: "已关闭",
};
export const OPEN_STATUSES: TicketStatus[] = ["new", "doing", "wait_customer", "wait_rd", "to_reply"];

export type TicketKind = "follow_up" | "rd_support" | "suggestion";
export const KIND_LABEL: Record<TicketKind, string> = {
  follow_up: "问题跟进",
  rd_support: "研发支持",
  suggestion: "产品建议",
};
export type Priority = "P0" | "P1" | "P2";
export type TicketSource = "conversation" | "suggestion" | "end" | "manual";
export const SOURCE_LABEL: Record<TicketSource, string> = {
  conversation: "会话里转的",
  suggestion: "AI 建议建单",
  end: "结束会话时建的",
  manual: "工单页新建",
};
export type CloseReason = "auto" | "manual" | "duplicate" | "mistake";
export const CLOSE_LABEL: Record<CloseReason, string> = {
  auto: "3 天没再提，自动关闭",
  manual: "手动关闭",
  duplicate: "重复，已取消",
  mistake: "误建，已取消",
};

export type SlaState = "ok" | "warning" | "overdue" | "paused" | "done";
export interface Sla {
  state: SlaState;
  /** 还没接单时看首次响应，接单后看给客户答复 */
  kind: "first_response" | "resolve";
  due_at: string | null;
  remaining_seconds: number | null;
  /** 「剩 2 小时」「超时 1 小时」「暂停计时」「已解决」 */
  label: string;
}

/** 列表里的提醒标签（只对负责人算；被 @ 的人有 mentioned） */
export type Attention = "new" | "overdue" | "warning" | "to_reply" | "customer_replied" | "ep_stale" | "ep_updated" | "mentioned";
export const ATTENTION_LABEL: Record<Attention, string> = {
  new: "分给你了，还没接单",
  overdue: "已超时",
  warning: "快到时限",
  to_reply: "待回复客户",
  customer_replied: "客户回了",
  ep_stale: "EP 好几天没动静",
  ep_updated: "EP 有新进展",
  mentioned: "有人 @ 你",
};

export interface TicketBrief {
  id: string;
  number: string;
  title: string;
  kind: TicketKind;
  priority: Priority;
  product: string;
  module: string;
  customer: string;
  group_name: string | null;
  status: TicketStatus;
  ep_number: string | null;
  assignee: StaffBrief | null;
  team_name: string | null;
  /** 我是协作人 */
  is_collaborator: boolean;
  sla: Sla;
  /** 有我还没看过的新动态 */
  unread: boolean;
  attention: Attention[];
  created_at: string;
  updated_at: string;
  solved_at: string | null;
  closed_at: string | null;
}

export type EventKind =
  | "created"
  | "accepted"
  | "assigned"
  | "transferred"
  | "collaborator_added"
  | "collaborator_removed"
  | "comment"
  | "status"
  | "field_changed"
  | "ep_filed"
  | "linked"
  | "solved"
  | "reopened"
  | "closed"
  | "sla_warning"
  | "sla_overdue"
  | "sla_reset"
  | "ep_stale"
  | "customer_replied"
  | "attachments_added"
  | "attachments_removed"
  | "rd_notified"
  | "rd_notify_failed"
  | "ep_submitted"
  | "ep_status_changed";

export interface TicketEvent {
  id: string;
  at: string;
  /** 姓名；系统动作是「系统」 */
  actor: string;
  kind: EventKind;
  /** 给人看的一句话 */
  text: string;
  data: Record<string, unknown> | null;
}

export interface TicketMessage {
  id: string;
  sender_name: string | null;
  sender_kind: SenderKind;
  content: string;
  sent_at: string;
  msg_type: string;
  attachment_id: string | null;
}

export interface TicketAttachment {
  id: string;
  file_name: string;
  mime: string;
  size?: number;
}

export interface TicketDetail extends TicketBrief {
  category: string;
  customer_version: string;
  environment: string;
  body: string;
  /** 正文里还写着「待补充」的段 */
  missing: string[];
  source: TicketSource;
  channel: Channel | null;
  group_id: string | null;
  conversation_id: string | null;
  source_suggestion_id: string | null;
  close_reason: CloseReason | null;
  merged_into: { id: string; number: string } | null;
  creator: StaffBrief | null;
  accepted_at: string | null;
  first_response_due: string | null;
  resolve_due: string | null;
  ep_status: string | null;
  ep_filed_at: string | null;
  ep_filed_by: string | null;
  ep_url: string | null;
  /** 研发接口人的泡泡账号（公司邮箱） */
  rd_contact: string | null;
  /** 刚才提 EP / 通知研发时，泡泡机器人发卡片的结果 */
  notify?: { ok: boolean; to: string; error?: string };
  /** 一键提 EP 的进度：提交中、已提并核对、已提未核对、结果不明（自动对账中）、失败 */
  ep_submit_state?: EpSubmitState | null;
  /** 刚才一键提 EP 的结果 */
  submit?: EpSubmitInfo;
  solution: string | null;
  replied_customer: boolean;
  candidate: { id: string; status: string } | null;
  collaborators: StaffBrief[];
  links: { id: string; channel: Channel; group_id: string; group_name: string | null; linked_by: string; linked_at: string }[];
  messages: TicketMessage[];
  attachments: TicketAttachment[];
  events: TicketEvent[];
  permissions: { can_edit: boolean; can_transfer: boolean; can_accept: boolean };
}

/** AI 预填的工单草稿；人改过以后原样交给新建接口 */
export interface TicketDraft {
  title: string;
  kind: TicketKind;
  priority: Priority;
  priority_reason?: string;
  product: string;
  module: string;
  category: string;
  customer: string;
  customer_version: string;
  environment: string;
  /** 档案卡 / 聊天 / 空 */
  customer_source?: string;
  body: string;
  missing: string[];
  /** 给客户的回执草稿 */
  receipt: string;
  assignee: StaffBrief | null;
  assignee_reason: string;
  channel: Channel | null;
  group_id: string | null;
  group_name: string | null;
  source_message_ids: string[];
  attachment_ids: string[];
  attachments: TicketAttachment[];
  /** 聊天里有、但 AI 判断和这个问题无关的图和文件：不带进工单（弹窗里可以「都带上」） */
  hidden_attachment_ids?: string[];
  hidden_attachments?: TicketAttachment[];
  duplicates: (TicketBrief & { reason?: string })[];
}

export interface TicketOptions {
  kinds: { value: TicketKind; label: string }[];
  priorities: { value: Priority; label: string; desc: string; first_response: string; resolve: string }[];
  statuses: { value: TicketStatus; label: string }[];
  products: string[];
  modules: Record<string, string[]>;
  categories: string[];
  environments: string[];
  ep_targets: Record<string, { ticket: string; suggestion: string } | null>;
  /** 配好了泡泡机器人，提 EP 时可以通知研发 */
  popo_ready?: boolean;
  /** 最近通知过的研发 */
  rd_contacts?: string[];
}

export interface EpDraft {
  title: string;
  body: string;
  classification: { label: string; value: string }[];
  target: { name: string; kind: string; url: string } | null;
  missing: string[];
  ready: boolean;
}

export type EpSubmitState = "submitting" | "created" | "unverified" | "unknown" | "failed" | "linked";

export interface EpModule {
  id: number;
  name: string;
  default_handler_email: string | null;
  default_handler_name: string | null;
}
export interface EpCustomer {
  id: number;
  label: string;
}

/** 一键提到 EP 的表单：模块、处理人、客户、版本都从 EP 线上拿 */
export interface EpForm {
  advise?: boolean;
  revision?: string;
  projects?: { id: number; name: string }[];
  project_id?: number | null;
  supported: boolean;
  /** 不能一键提时的原因，界面退回手工提 */
  reason: string | null;
  /** options：能改提到的子产品（只有按样板提的产品才有，如数据中台） */
  target: { sub_product_id: number; name: string; kind: string; options?: { id: number; name: string }[] } | null;
  /** 按样板提（数据中台，12-17 定）：负责人留空要选、模块要确认、报告人可改、描述分三段 */
  template?: boolean;
  /** 样板三段，工单里能带的先带上 */
  sections?: EpSections | null;
  /** 模块（可能是 AI 猜的）要人点一下确认才能提交 */
  module_confirm?: boolean;
  /** 预选的模块是 AI 按工单内容猜的（工单里写的模块和 EP 对不上） */
  module_guessed?: boolean;
  submitter_email: string | null;
  title: string;
  priority: Priority;
  level: number;
  modules: EpModule[];
  module_id: number | null;
  handler_email: string | null;
  customer: { query: string; options: EpCustomer[]; selected: EpCustomer | null };
  /** select：EP 版本列表；custom：字段自带的下拉（数据中台的「发现问题版本」）；text：填客户实际版本。label 是 EP 里这个字段的名字 */
  version: { mode: "text" | "select" | "custom"; label?: string; value: string; options?: { id: number; name: string }[]; selected_id: number | null };
  /** EP 别的必填下拉（如数据中台的「严重程度」，默认预选「正常」） */
  extras?: { id: number; name: string; options: { id: number; label: string }[]; selected_id: number | null }[];
  /** 正文预览（HTML），图片先指向工作台的附件地址 */
  description_html: string;
  images: { attachment_id: string; file_name: string }[];
  files: { attachment_id: string; file_name: string }[];
  missing: string[];
  submit_state: EpSubmitState | null;
  ep_number: string | null;
}

/** 样板描述三段：1、版本 2、问题概要 3、问题详情 */
export interface EpSections {
  version: string;
  summary: string;
  detail: string;
}
export const EP_SECTION_LABELS: [keyof EpSections, string][] = [
  ["version", "1、版本"],
  ["summary", "2、问题概要"],
  ["detail", "3、问题详情"],
];

/** 已有 EP 需求和建议，与研发支持工单分开处理。 */
export interface EpMatch {
  kind: "Feature" | "Feedback";
  id: number;
  name: string;
  state_name: string;
  url: string;
  confidence: "high" | "possible";
  reason: string;
}
export interface EpMatches {
  revision: string;
  complete: boolean;
  reason: string;
  candidates: EpMatch[];
}

export interface EpDuplicate {
  id: number;
  name: string;
  state: number;
  state_name: string;
  url: string;
}

/** 提单超时后 EP 上找到的同名单：对不上的写在 mismatch 里，要同事确认是不是这张 */
export interface EpCandidate extends EpDuplicate {
  mismatch: string[];
}

export interface EpSubmitInfo {
  state: EpSubmitState;
  ep_number: string | null;
  /** 核对时找到、但没自动记下的同名单 */
  candidates?: EpCandidate[];
  url: string | null;
  elapsed_ms: number;
  warnings: string[];
}

export interface EpSubmitBody {
  project_id?: number;
  dismissed_matches?: string[];
  revision?: string;
  module_id: number;
  handler_email: string;
  customer_id: number;
  customer_label: string;
  version_id?: number | null;
  version_text?: string | null;
  extras?: Record<number, number>;
  notify: boolean;
  ignore_duplicates: boolean;
  /** 以下只在按样板提时传 */
  sub_product_id?: number | null;
  sections?: EpSections;
  submit_email?: string;
  module_confirmed?: boolean;
}

export type EpSubmitResult =
  | { kind: "done"; ticket: TicketDetail }
  | { kind: "duplicates"; items: EpDuplicate[] }
  | { kind: "unknown" };

export type TicketView = "mine" | "team" | "unassigned" | "all";
export type TicketState = "open" | "done" | "all";

export interface TicketList {
  items: TicketBrief[];
  total: number;
  /** team 为 null：不在任何组也不带组，没有「本组」页签；all 只有管理员有 */
  counts: { mine: number; team: number | null; unassigned: number; all: number | null };
}

export interface TicketSummary {
  attention: number;
  mine_open: number;
  /** 我管的组里已超时的（组长：带的组；管理员：自己的组，不在组的管理员兜底没组长的组和没人接的） */
  team_overdue: number;
  unassigned: number;
  /** 这些超时单在哪个页签能看到 */
  overdue_view: "team" | "all" | null;
}

const patch = <T>(url: string, body: unknown) => call<T>(url, { method: "PATCH", body: JSON.stringify(body) });
const q = (params: Record<string, string | number | null | undefined>) =>
  new URLSearchParams(
    Object.entries(params).flatMap(([k, v]) => (v === null || v === undefined || v === "" ? [] : [[k, String(v)]])),
  ).toString();

/** team：按组筛，组 id，或 "none" 表示没分组的 */
export const fetchTickets = (p: { view: TicketView; state: TicketState; q?: string; team?: string; limit?: number; offset?: number }) =>
  call<TicketList>(`/api/tickets?${q(p)}`);
export const fetchTicketSummary = () => call<TicketSummary>("/api/tickets/summary");
export const fetchTicket = (id: string) => call<TicketDetail>(`/api/tickets/${id}`);
export const fetchGroupTickets = (channel: Channel, group_id: string) =>
  afterChat(channel, group_id).then(() => call<TicketBrief[]>(`/api/tickets/by-group?${q({ channel, group_id })}`));
export const fetchEndCheck = (channel: Channel, group_id: string) =>
  call<{ ask: boolean; reason: string; open_tickets: TicketBrief[] }>(`/api/tickets/end-check?${q({ channel, group_id })}`);

let optionsCache: Promise<TicketOptions> | null = null;
export const fetchTicketOptions = () => {
  optionsCache ??= call<TicketOptions>("/api/tickets/options").catch((e) => {
    optionsCache = null;
    throw e;
  });
  return optionsCache;
};

export interface PrefillRequest {
  channel?: Channel | null;
  group_id?: string | null;
  suggestion_id?: string | null;
  message_ids?: string[];
  text?: string;
  attachment_ids?: string[];
  kind?: TicketKind | null;
  /** 从哪建的单：后台按它算默认负责人，和保存时一致 */
  source?: TicketSource;
}
export const prefillTicket = (body: PrefillRequest) => post<TicketDraft>("/api/tickets/prefill", body);

export interface CreateTicket {
  title: string;
  kind: TicketKind;
  priority: Priority;
  product: string;
  module: string;
  category: string;
  customer: string;
  customer_version: string;
  environment: string;
  body: string;
  source: TicketSource;
  channel: Channel | null;
  group_id: string | null;
  source_suggestion_id: string | null;
  source_message_ids: string[];
  attachment_ids: string[];
  /** 聊天里带进来、在弹窗里去掉的：建单后不列进截图和文件、不随 EP 上传 */
  hidden_attachment_ids: string[];
  /** 不传按规则分；null 是待分配 */
  assignee_id?: string | null;
  /** 不新建，挂到这张已有工单下 */
  link_to?: string | null;
}
export const createTicket = (body: CreateTicket) => post<TicketDetail>("/api/tickets", body);

export type TicketEdit = Partial<
  Pick<TicketDetail, "title" | "kind" | "priority" | "product" | "module" | "category" | "customer" | "customer_version" | "environment" | "body">
>;
export const editTicket = (id: string, body: TicketEdit) => patch<TicketDetail>(`/api/tickets/${id}`, body);
export const acceptTicket = (id: string) => post<TicketDetail>(`/api/tickets/${id}/accept`);
export const setTicketStatus = (
  id: string,
  body: { to: Exclude<TicketStatus, "new" | "solved">; note?: string; close_reason?: CloseReason; merged_into?: string },
) => post<TicketDetail>(`/api/tickets/${id}/status`, body);
export const transferTicket = (id: string, to_staff_id: string, reason: string) =>
  post<TicketDetail>(`/api/tickets/${id}/transfer`, { to_staff_id, reason });
export const addCollaborator = (id: string, staff_id: string) =>
  post<TicketDetail>(`/api/tickets/${id}/collaborators`, { staff_id });
/** 只回 {ok}：把自己移出协作后可能就看不到这张工单了，前端自己重新加载 */
export const removeCollaborator = (id: string, staff_id: string) =>
  call<{ ok: boolean }>(`/api/tickets/${id}/collaborators/${staff_id}`, { method: "DELETE" });
export const commentTicket = (id: string, text: string, mention_ids: string[]) =>
  post<TicketDetail>(`/api/tickets/${id}/comments`, { text, mention_ids });
export const fileEp = (id: string, ep_number: string, rd_contact = "") =>
  post<TicketDetail>(`/api/tickets/${id}/ep`, { ep_number, rd_contact });
export const notifyRd = (id: string, rd_contact: string) => post<TicketDetail>(`/api/tickets/${id}/notify-rd`, { rd_contact });
export const addTicketAttachments = (id: string, attachment_ids: string[]) =>
  post<TicketDetail>(`/api/tickets/${id}/attachments`, { attachment_ids });
/** 去掉一个不要的截图或文件（聊天记录里照样看得到） */
export const removeTicketAttachment = (id: string, attachmentId: string) =>
  call<TicketDetail>(`/api/tickets/${id}/attachments/${attachmentId}`, { method: "DELETE" });
export const fetchEpMatches = (id: string, signal: AbortSignal) =>
  call<EpMatches>(`/api/tickets/${id}/ep-matches`, { signal });
export const linkEpMatch = (ticketId: string, { kind, id, name }: EpMatch, revision: string) =>
  post<TicketDetail>(`/api/tickets/${ticketId}/ep-link`, { kind, id, name, revision });
export const fetchEpDraft = (id: string) => call<EpDraft>(`/api/tickets/${id}/ep-draft`);
export const fetchEpForm = (id: string, subProductId?: number | null) =>
  call<EpForm>(`/api/tickets/${id}/ep-form${subProductId ? `?sub_product_id=${subProductId}` : ""}`);
export const searchEpCustomers = (id: string, q: string, subProductId?: number | null) =>
  call<EpCustomer[]>(
    `/api/tickets/${id}/ep-customers?q=${encodeURIComponent(q)}${subProductId ? `&sub_product_id=${subProductId}` : ""}`,
  );

/** 一键提到 EP。查重有相似单据（409 带 duplicates）、EP 没及时回话（202 结果不明）单独返回，其余错误照常抛出 */
export async function submitEp(id: string, body: EpSubmitBody): Promise<EpSubmitResult> {
  const res = await fetch(`/api/tickets/${id}/ep-submit`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }).catch((error) => {
    // 请求送达后连接断开，不能让产品建议直接重提。
    if (body.project_id) return null;
    throw error;
  });
  if (!res) return { kind: "unknown" };
  let data: unknown = null;
  try {
    data = await res.json();
  } catch {
    /* 没有正文 */
  }
  const obj = (data ?? {}) as Record<string, unknown>;
  const detail = (obj.detail ?? obj) as Record<string, unknown> | string;
  if (body.project_id && (res.status >= 500 || (res.ok && (!obj.ep_number || obj.id !== id)))) return { kind: "unknown" };
  if (res.status === 409 && typeof detail === "object" && Array.isArray(detail.duplicates)) {
    return { kind: "duplicates", items: detail.duplicates as EpDuplicate[] };
  }
  // 网关等太久断开（502/504）时后台其实还在提，按结果不明处理，免得重复提交
  if (res.status === 202 || res.status === 502 || res.status === 504 || (res.ok && obj.state === "unknown")) return { kind: "unknown" };
  if (!res.ok) {
    const msg = typeof detail === "string" ? detail : Array.isArray(obj.detail) ? "填写的内容不对" : String(detail.message ?? res.status);
    throw new Error(msg);
  }
  return { kind: "done", ticket: data as TicketDetail };
}
export const reconcileEp = (id: string) => post<TicketDetail>(`/api/tickets/${id}/ep-reconcile`);
export const solutionDraft = (id: string) => post<{ solution: string }>(`/api/tickets/${id}/solution-draft`);
export const replyDraft = (id: string) => post<{ reply: string }>(`/api/tickets/${id}/reply-draft`);
export const solveTicket = (id: string, solution: string, replied_customer: boolean) =>
  post<TicketDetail>(`/api/tickets/${id}/solve`, { solution, replied_customer });
export const batchTransfer = (ticket_ids: string[], to_staff_id: string, reason: string) =>
  post<{ items: TicketBrief[] }>("/api/tickets/batch-transfer", { ticket_ids, to_staff_id, reason });

/** 正文里的「【待补充：…】」：显示时标出来 */
export const TODO_RE = /【待补充[^】]*】/g;

export const isOpen = (s: TicketStatus) => OPEN_STATUSES.includes(s);
