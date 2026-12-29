import { afterChat } from "./chatFirst";
import type { AssignmentSnapshot, Snapshot, SyncStatus } from "./ops/data";
export type Channel = "wecom" | "dingtalk" | "feishu" | "popo";

export const CHANNEL_LABEL: Record<Channel, string> = {
  wecom: "企业微信",
  dingtalk: "钉钉",
  feishu: "飞书",
  popo: "泡泡",
};

/** 发送人来自哪里：本企业员工 / 微信用户 / 其他企业的企业微信用户 / 渠道分不出细类的外部人员 / 在泡泡里提问的公司同事 */
export type SenderKind = "internal" | "wechat" | "wecom" | "external" | "corp";

export interface Message {
  id: string;
  channel: Channel;
  external_id: string;
  group_id: string;
  group_name: string | null;
  is_external_group: boolean;
  sender_id: string;
  sender_name: string | null;
  msg_type: string;
  content: string;
  sent_at: string;
  received_at: string;
  from_customer: boolean;
  sender_kind: SenderKind;
  attachment: Attachment | null;
  media_error: string | null;
  /** 发的人在群里撤回了这条 */
  recalled_at?: string | null;
  /** 群里有人对这条点的表情回应（钉钉），只显示、不算回复 */
  reactions?: Reaction[] | null;
  /** 在工作台发出的：哪位同事发的（借别组的号自己发的也放右边） */
  sent_by?: string | null;
  /** 我方回客户用的号发的：企业微信发送号、飞书机器人、钉钉专用号、泡泡公用账号 */
  our_account?: boolean;
  /** 而且是自己组用的号：放右边，不管是组里哪位同事用它发的（泡泡 #44、用户 12-18 定） */
  own_account?: boolean;
  /** 这个号是哪个组用的（企业微信发送号才有） */
  account_team?: string | null;
  /** 引用回复：被引用的那条在工作台里的编号。知道是哪条才有：工作台里发的（#90）、钉钉和飞书的（#89） */
  quoted_id?: string | null;
  /** 被引用的是图片、视频、文件时那条的附件，不在已加载的聊天记录里也能直接看 */
  quoted_attachment?: Attachment | null;
  /** 转发的聊天记录展开后的样子（企业微信）：里面的文字、图片、文件 */
  record?: ChatRecord | null;
}

export interface ChatRecordItem {
  kind: "text" | "image" | "file" | "video" | "other";
  /** 这一句原来发的时间（毫秒） */
  at: number | null;
  text?: string;
  name?: string;
  size?: number;
  /** 图片、文件下载到工作台以后才有 */
  attachment?: Pick<Attachment, "id" | "filename" | "mime" | "size"> | null;
  /** 没下载下来的原因 */
  error?: string | null;
}

export interface ChatRecord {
  title: string;
  items: ChatRecordItem[];
}

export interface Reaction {
  emoji: string;
  /** 点了这个表情的人（钉钉没给名字时为空，只有人数） */
  users: string[];
  count: number;
}

export type ExtractStatus = "pending" | "done" | "failed" | "skipped";

export interface Attachment {
  id: string;
  filename: string;
  mime: string;
  size: number;
  /** 客户发的图片、文件自动识别成文字的结果（给 AI 建议用）；技术支持上传的、上线前的老附件为 null */
  extract_status?: ExtractStatus | null;
  extracted_text?: string | null;
  extract_error?: string | null;
}

export const attachmentUrl = (id: string, download = false) =>
  `/api/attachments/${id}${download ? "?download=true" : ""}`;

export type SuggestionStatus =
  | "generating"
  | "ready"
  | "failed"
  | "adopted"
  | "edited"
  | "dismissed"
  /** 结束会话时还没回复，随会话一起结束 */
  | "closed"
  /** 客户接着又说了话，这条并进了同一轮后面那条建议（merged_into） */
  | "merged"
  /** 之后我方在群里回了话（工作台发出，或直接在企业微信、钉钉、飞书里说），这条一并算已回复；handled_by 是回话的人 */
  | "answered";

/** 生成建议时从售后数字人查到的一条参考知识。 */
export interface KnowledgeRef {
  ref: string;
  /** card 纠错卡 / manual 产品手册 / faq / ticket 历史工单 / bug 缺陷单 等 */
  kind: string;
  /** 适用分支：有数 / 知数 / 数据中台 / 通用 */
  branch: string;
  title: string;
  source_id: string;
  url: string | null;
  /** 纠错卡状态，draft 表示技术支持还没确认 */
  card_status: string | null;
  snippet: string;
  /** 建议是否实际引用了这条 */
  cited: boolean;
  /** 相似问答（工作台知识、历史回复）：写的人、当时的群、相似度 */
  author?: string | null;
  group_name?: string | null;
  score?: number | null;
}

/** 采纳情况：原样采纳 / 小改 / 大改 / 未用 */
export type Adoption = "exact" | "minor" | "major" | "unused";
export const ADOPTION_LABEL: Record<Adoption, string> = { exact: "原样采纳", minor: "小改", major: "大改", unused: "未用" };

export type CandidateStatus = "proposed" | "pending" | "approved" | "rejected" | "retired" | "declined" | "not_general";
/** 分级审核：unchecked 待检查 / observing 观察中 / auto 自动收录 / manual 转人工 / duplicate 和已有知识重复；空是早期版本的 */
export type AutoState = "unchecked" | "observing" | "auto" | "manual" | "duplicate";
export type AutoFlag = "customer_specific" | "sensitive" | "messy" | "unsure" | "conflict" | "still_asking" | "ticket";
export const AUTO_FLAG_LABEL: Record<AutoFlag, string> = {
  customer_specific: "可能只适用这个客户",
  sensitive: "可能含敏感信息",
  messy: "前面答错过或绕了几轮",
  unsure: "AI 没把握",
  conflict: "和已有知识不一致",
  still_asking: "客户后续还在追问",
  ticket: "来自工单，请人工确认",
};
export const AUTO_REVIEWER = "AI 自动收录";

export interface Suggestion {
  id: string;
  message_id: string;
  status: SuggestionStatus;
  content: string | null;
  can_answer: boolean | null;
  confidence: "high" | "medium" | "low" | null;
  reason: string | null;
  model: string | null;
  error: string | null;
  /** 参考知识，引用的排在前面 */
  knowledge: KnowledgeRef[];
  /** 知识库没查成的原因 */
  knowledge_error: string | null;
  /** 没查售后数字人的原因（寒暄、没配置） */
  knowledge_note?: string | null;
  /** AI 判断是否需要回复 */
  needs_reply?: boolean | null;
  /** AI 判为无需回复、自动标记的 */
  auto_dismissed?: boolean;
  reopened_by?: string | null;
  adoption?: Adoption | null;
  adoption_score?: number | null;
  /** 回复是和 AI 对话润色出来的 */
  via_chat?: boolean;
  /** 生成时带给 AI 的客户档案：哪家客户、建议卡上显示的一句摘要 */
  profile?: { customer: string | null; summary: string } | null;
  /** 这条建议回的是哪几条客户消息（同一轮连发或几个人各说的），按时间顺序，最后一条是自己 */
  covers?: string[];
  /** 已并入的那条建议（status 为 merged 时） */
  merged_into?: string | null;
  /** 待回复收敛：AI 看这一轮和后面最新一轮是同一件事（或不用单独回），并了过去，这里是理由 */
  fold_note?: string | null;
  /** AI 结合上下文补全的、这一轮要解决的问题 */
  question?: string | null;
  /** 查的是哪个产品的知识 */
  products?: ProductCode[] | null;
  /** 产品怎么定的：manual 管理员指定 / group 群名 / ai AI 判断 / all 几个都查 / override 技术支持改的 */
  product_source?: ProductSource | null;
  product_reason?: string | null;
  product_corrected_by?: string | null;
  /** 依据文档里的截图（公开帮助文档上的），可以加入回复一起发 */
  images?: DocImage[] | null;
  /** 回复发出后 AI 判断要不要沉淀成知识 */
  candidate?: { id: string; status: CandidateStatus; question: string; auto_state?: AutoState | null; auto_due_at?: string | null } | null;
  final_content: string | null;
  delivery: string | null;
  send_status: SendStatus | null;
  send_error: string | null;
  sent_at: string | null;
  note: string | null;
  handled_by: string | null;
  handled_at: string | null;
  /** AI 没答上：客服大改或没用 AI 建议、转给同事求助（escalated 是早期的转人工），进知识库的待补知识 */
  missed?: Missed | null;
  missed_by?: string | null;
  missed_at?: string | null;
  /** AI 觉得该建工单的理由（答不上、像故障或要上环境查）；空是不建议 */
  ticket_hint?: string | null;
  /** 这一轮转成（或挂到）了哪张工单 */
  ticket?: { id: string; number: string; status: string } | null;
  /** 分技术支持和运维的群（如 BI）：AI 判断这一轮归谁。pending 还在判断，none 是寒暄致谢、不改分工 */
  duty?: Duty | null;
  /** AI 判断归谁的一句理由 */
  duty_reason?: string | null;
  /** 两边都要的一轮：哪一边已经处理完（回了、点了不用回、结束了自己那边） */
  sides_done?: SideDone[] | null;
  /** AI 写的一句话版本（40 字以内，只留结论或下一步） */
  short_reply?: string | null;
  /** 我方的回复属于哪一类：answer 实质答复 / ack 接住（收到、好的）/ hold 先稳住（稍等，我看下）/ ask 追问信息 */
  reply_kind?: ReplyKind | null;
  /** 发实质答复那一刻 AI 建议生成好了没有 */
  ai_ready?: boolean | null;
  /** 先接住的那句话、时间、人 */
  ack_content?: string | null;
  acked_at?: string | null;
  acked_by?: string | null;
  /** 已经先接住、还在等正式答复：AI 建议照样能用，正式答复发出后挂回这一轮 */
  awaiting_answer?: boolean;
  waived_by?: string | null;
  /** AI 判断同事发的和 AI 建议意思一致（也算采纳） */
  same_meaning?: boolean | null;
  /** 同事点的「AI 建议为什么没用」 */
  unused_reason?: UnusedReason | null;
  created_at?: string;
  /** 最近一次改动的时间：生成中时就是开始生成的时间 */
  updated_at?: string;
}

export type ReplyKind = "answer" | "ack" | "hold" | "ask";
export const REPLY_KIND_LABEL: Record<ReplyKind, string> = { answer: "实质答复", ack: "接住", hold: "先稳住", ask: "追问信息" };
export type UnusedReason = "wrong" | "long" | "context" | "promise" | "style" | "late" | "other";
export const UNUSED_REASON_LABEL: Record<UnusedReason, string> = {
  wrong: "答错了",
  long: "太长太绕",
  context: "不了解情况",
  promise: "不能这样承诺",
  style: "口吻不对",
  late: "等不及",
  other: "其他",
};

export type Side = "support" | "ops";
export type Duty = "pending" | "support" | "ops" | "both" | "none";
export const SIDE_LABEL: Record<Side, string> = { support: "技术支持", ops: "运维" };
export interface SideDone {
  side: Side;
  by: string;
  at: string;
  /** reply 回了 / skip 点了这边不用回 / end 结束了自己那边 / group 我方的号直接在群里回的 */
  how: "reply" | "skip" | "end" | "group";
}

export type Missed = "rewritten" | "own" | "transfer" | "escalated" | "ticket";
export const MISSED_LABEL: Record<Missed, string> = {
  rewritten: "大改了 AI 建议",
  own: "没用 AI 建议，自己写的",
  transfer: "转给同事求助",
  escalated: "转人工（旧）",
  ticket: "转了工单",
};

export type SendStatus = "queued" | "sending" | "sent" | "failed" | "cancelled" | "manual";

/** 一台发送电脑上的发送程序，登录着一个企业微信号 */
export interface SendAgent {
  agent_id: string;
  last_seen: string;
  wecom_ready: boolean;
  detail: string | null;
  version: string | null;
  /** 登录的企业微信号（userid） */
  account_id?: string | null;
  account_name?: string | null;
  /** admin 管理员指定 / learned 按发出的消息自动认出 */
  account_source?: "admin" | "learned" | null;
  /** 这个号属于哪个组：回复由处理这个问题的同事所在组的号发 */
  team_id?: string | null;
  team_name?: string | null;
  /** 这个号所在的群，新会话分给它所属的组（如中台运维专用的号） */
  takes_groups?: boolean;
  /** 显示用：电脑名（号的名字） */
  label?: string;
  online?: boolean;
  /** 在线且企业微信已登录 */
  ready?: boolean;
  created_at?: string | null;
  /** 企业微信要扫码（弹出安全验证、退出了登录）时发送程序传上来的画面的情况；画面本身只有管理员能看 */
  scan?: AgentScan | null;
  /** 发送程序会传扫码画面、会照做「刷新二维码」等（0.9.0 起） */
  can_scan?: boolean;
  /** 这个号的手机在谁手上：要扫码时泡泡也提醒他，他也能看这台的二维码 */
  holder_id?: string | null;
  holder_name?: string | null;
}

/** 发送电脑上企业微信要扫码的情况 */
export interface AgentScan {
  /** login 要扫码登录；verify 弹出了扫码安全验证；screen 没登录、画面上没认出二维码；not_running 企业微信没有运行 */
  kind: "login" | "verify" | "screen" | "not_running";
  note: string;
  /** 画面编号：换了画面就变 */
  seq: number;
  has_image: boolean;
  width: number;
  height: number;
  captured_at: string;
  /** 这一次要扫码从什么时候开始 */
  since: string;
  /** 二维码在画面里的位置：左、上、右、下 */
  qr: number[] | null;
  /** 验证窗口上的倒计时到点的时间（到点企业微信自动退出登录） */
  expires_at: string | null;
}

/** 要扫码、没登录：这台现在发不了 */
export const scanBlocking = (s: AgentScan | null | undefined) => !!s && s.kind !== "not_running";
export const scanImageUrl = (agent_id: string, seq: number) =>
  `/api/send/agents/${encodeURIComponent(agent_id)}/scan/image?seq=${seq}`;
export const refreshScan = (agent_id: string) =>
  post<{ queued: boolean }>(`/api/send/agents/${encodeURIComponent(agent_id)}/scan/refresh`);
export const clickScan = (agent_id: string, seq: number, x: number, y: number) =>
  post<{ queued: boolean }>(`/api/send/agents/${encodeURIComponent(agent_id)}/scan/click`, { seq, x, y });
export const openWecom = (agent_id: string) =>
  post<{ queued: boolean }>(`/api/send/agents/${encodeURIComponent(agent_id)}/scan/open`);

export const agentLabel = (a: Pick<SendAgent, "agent_id" | "label">) => a.label || a.agent_id;

/** 这个群这条回复由哪个号发（按当前同事所在的组） */
export interface SendRoute {
  team_id: string | null;
  team_name: string | null;
  agent: { agent_id: string; label: string; ready: boolean } | null;
  /** 本组的号都不在线时，可以改用的别组的号（要同事确认） */
  confirm: { agent_id: string; label: string } | null;
  /** 选不出号的原因 */
  message: string | null;
  accounts: {
    agent_id: string;
    label: string;
    team_id: string | null;
    team_name: string | null;
    /** 在不在这个群里：null 表示不知道 */
    member: boolean | null;
    ready: boolean;
    /** 是这个群它那个组的主发送号 */
    primary: boolean;
  }[];
}

export interface SendState {
  enabled: boolean;
  ready: boolean;
  /** 在线的发送电脑 */
  agents: SendAgent[];
  /** 最近几天连过、现在离线的发送电脑叫什么 */
  offline?: string[];
  /** 飞书机器人：后端直接发，不经过发送电脑；没配飞书时是 null */
  feishu?: FeishuState | null;
  /** 钉钉账号：后端用钉钉官方命令行工具以这个账号的身份收发；没开钉钉时是 null */
  dingtalk?: DingTalkState | null;
  /** 泡泡公用账号：后端直接发；没开泡泡渠道时是 null */
  popo?: PopoState | null;
}

/** 飞书机器人的连接状态 */
export interface FeishuState {
  enabled: boolean;
  /** 已配置、认出了机器人、长连接连着：可以发 */
  ready: boolean;
  connected: boolean;
  bot_name: string | null;
  /** 没就绪的原因 */
  detail: string | null;
  last_event_at: string | null;
  /** 上线测试期只允许往这些群发；null 是不限 */
  allow_chats: string[] | null;
  /** listen：长连接实时收；poll：每分钟读一次群消息（和七鱼并行）；mixed：有的机器人实时、其余轮询 */
  mode?: "listen" | "poll" | "mixed" | null;
  /** 收消息方式的一句话说明，比如「BI-小易实时收消息；平台-小帆和七鱼并行，每分钟读一次」 */
  mode_note?: string | null;
}

/** 机器人进过的飞书群 */
export interface FeishuChat {
  chat_id: string;
  name: string | null;
  external: boolean;
  /** 机器人现在还在不在群里 */
  bot_in: boolean;
  /** 哪个机器人在这个群收发 */
  bot_name?: string | null;
  /** 上线测试期只收部分群的消息：false 是机器人在群里、但工作台暂时不收 */
  receiving?: boolean;
  joined_at: string | null;
  left_at: string | null;
  last_synced_at: string | null;
  last_error: string | null;
  message_count: number;
  last_message_at: string | null;
  owner: StaffBrief | null;
}

export const fetchFeishuChats = () => call<FeishuChat[]>("/api/feishu/chats");
/** 立即补拉这个群最近的历史消息，返回新进来的条数 */
export const syncFeishuChat = (chatId: string) =>
  post<{ created: number }>(`/api/feishu/chats/${encodeURIComponent(chatId)}/sync`);

/** 泡泡公用账号「有数支持」：同事私聊它、在群里提问都进工作台，回复由它直接发出 */
export interface PopoState {
  enabled: boolean;
  /** 配了接口凭据、取得到令牌：可以发 */
  ready: boolean;
  account_name: string;
  /** 没就绪的原因 */
  detail: string | null;
  last_event_at: string | null;
  /** 收不收同事发给它的私聊 */
  p2p_enabled: boolean;
  /** 收哪些群：all 收到的都要，none 都不收，或群号列表 */
  receive_groups: "all" | "none" | string[];
  /** 上线测试期只往这些群发；空是不限 */
  allow_groups: string[];
}

/** 收到过消息的泡泡群 */
export interface PopoChat {
  group_id: string;
  /** 从泡泡查到的群名，查不到时由管理员填 */
  name: string | null;
  /** 管理员可以关掉某个群：关了这个群的消息不进工作台 */
  receiving: boolean;
  /** 这个群收全部消息；否则只收得到 @ 公用账号的 */
  all_messages: boolean;
  /** 测试期能往这个群发 */
  test_send: boolean;
  message_count: number;
  last_message_at: string | null;
  first_seen_at: string | null;
  last_error: string | null;
  owner: StaffBrief | null;
}

export interface PopoChats {
  groups: PopoChat[];
  /** 同事私聊它的会话 */
  p2p: { count: number; last_message_at: string | null };
}

export const fetchPopoChats = () => call<PopoChats>("/api/popo/chats");
export const setPopoChatReceiving = (groupId: string, receiving: boolean) =>
  call<PopoChat>(`/api/popo/chats/${encodeURIComponent(groupId)}`, { method: "PATCH", body: JSON.stringify({ receiving }) });

/** 工作台用来收发钉钉群消息的钉钉账号（以这个人本人的身份，客户看不到机器人） */
export interface DingTalkState {
  enabled: boolean;
  /** 已登录、在收消息：可以发 */
  ready: boolean;
  logged_in: boolean;
  /** 实时收消息的连接是否连着 */
  connected: boolean;
  account_name: string | null;
  /** 账号所属的钉钉组织 */
  corp_name: string | null;
  /** 没就绪的原因 */
  detail: string | null;
  last_event_at: string | null;
  /** 上线测试期只允许往这些群发；null 是不限 */
  allow_chats: string[] | null;
  /** 上线测试期只收这些群；null 是账号在的群都收 */
  receive_chats?: string[] | null;
  /** listen：实时收；poll：定时读群消息 */
  mode?: "listen" | "poll" | null;
}

/** 在钉钉上确认登录：打开网址、核对确认码，用工作台专用的钉钉账号点同意 */
export interface DingTalkLogin {
  state: "idle" | "waiting" | "done" | "failed" | "expired";
  url: string | null;
  code: string | null;
  started_at: string | null;
  error: string | null;
}

/** 工作台钉钉账号所在的群 */
export interface DingTalkChat {
  cid: string;
  name: string | null;
  external: boolean;
  member_count: number | null;
  /** 账号现在还在不在群里 */
  in_group: boolean;
  /** 上线测试期只收部分群：false 是账号在群里、但工作台暂时不收 */
  receiving?: boolean;
  joined_at: string | null;
  left_at: string | null;
  last_synced_at: string | null;
  last_error: string | null;
  message_count: number;
  last_message_at: string | null;
  owner: StaffBrief | null;
}

export const fetchDingTalkChats = () => call<DingTalkChat[]>("/api/dingtalk/chats");
/** 立即补拉这个群最近的历史消息，返回新进来的条数 */
export const syncDingTalkChat = (cid: string) =>
  post<{ created: number }>(`/api/dingtalk/chats/${encodeURIComponent(cid)}/sync`);
export const fetchDingTalkLogin = () => call<DingTalkLogin>("/api/dingtalk/login");
/** 开始登录钉钉账号（已经在等确认时返回同一个） */
export const startDingTalkLogin = () => post<DingTalkLogin>("/api/dingtalk/login");
export const logoutDingTalk = () => post<{ ok: boolean }>("/api/dingtalk/logout");

/**
 * 发不出去时让同事找谁（12-07 用户定）：同事们不在客户群里，没有「复制后自己发」这条路，
 * 一律请他们在泡泡群里 @ 技术支持小易 机器人，或直接找易永洁。后端 send_queue.SEND_HELP 与此一致。
 */
export const SEND_HELP = "请在泡泡「大数据客户成功部」群 @技术支持小易，或直接找易永洁";

/** 发消息的是谁：企业微信靠发送电脑操作客户端，飞书由机器人直接发，钉钉、泡泡由工作台用各自的账号直接发 */
export const SENDER_OF: Record<Channel, string> = { wecom: "发送电脑", feishu: "飞书机器人", dingtalk: "钉钉账号", popo: "泡泡账号" };

export interface InboxItem {
  message: Message;
  suggestion: Suggestion | null;
}

/** 登录过期或没登录：页面收到这个事件后回到登录页 */
export const AUTH_REQUIRED = "auth-required";

/** 处理这个问题的组发消息用的企业微信都没连上（或都没发出），问同事要不要改用别组在群里的号 */
export class ConfirmAgentError extends Error {
  constructor(message: string, readonly agentId: string, readonly label: string) {
    super(message);
  }
}

/** 工作台给的原因（「…没连上。要改用 X 发吗？」）只留前半句，问句由页面自己写 */
export const reasonOf = (message: string) => {
  const reason = message.split("。要改用")[0].replace(/[。，；\s]+$/, "");
  return reason ? `${reason}。` : "";
};

// 校验错误里的字段名换成界面上的叫法
const FIELD_LABEL: Record<string, string> = {
  title: "标题",
  environment: "环境",
  customer_version: "客户实际版本",
  customer: "客户",
  product: "产品",
  module: "业务模块",
  category: "问题类别",
  priority: "优先级",
  kind: "类型",
  body: "正文",
  text: "内容",
  name: "名字",
};

/** 一条 FastAPI 校验错误 → 中文（12-11 建工单「环境」超长，提示是英文的「String should have at most 16 characters」，同事看不懂） */
export function invalidReason(x: { type?: string; msg?: string; loc?: (string | number)[]; ctx?: { max_length?: number; min_length?: number } }) {
  const msg = x.msg ?? "";
  if (msg.startsWith("Value error, ")) return msg.slice("Value error, ".length);
  const key = [...(x.loc ?? [])].reverse().find((v) => typeof v === "string" && v !== "body") as string | undefined;
  const field = key ? FIELD_LABEL[key] ?? `「${key}」` : "填写的内容";
  if (x.type === "string_too_long") return `${field}太长了，最多 ${x.ctx?.max_length} 个字，请改短后再保存`;
  if (x.type === "string_too_short" || x.type === "missing") return `${field}没填`;
  if (x.type === "too_long") return `${field}太多了`;
  return `${field}填得不对`;
}

export async function failure(res: Response): Promise<Error> {
  let detail = `${res.status}`;
  try {
    const d = (await res.json()).detail;
    if (d && typeof d === "object" && !Array.isArray(d) && d.code === "confirm_agent") {
      return new ConfirmAgentError(String(d.message ?? ""), String(d.agent_id), String(d.label ?? d.agent_id));
    }
    // FastAPI 校验错误的 detail 是数组：自己写的原因去掉开头的 "Value error, "，其余换成看得懂的中文
    detail = Array.isArray(d) ? d.map(invalidReason).join("；") : d ?? detail;
  } catch {
    /* 非 JSON 错误：前面的网页服务器直接挡下的，换成看得懂的话 */
    if (res.status === 413) detail = "文件太大，超过了工作台的上传上限，请压缩或拆开后再发，或改发网盘链接";
    else if (res.status === 502 || res.status === 504) detail = "工作台后台暂时连不上，请稍后再试";
  }
  if (res.status === 401 && !res.url.includes("/api/auth/")) window.dispatchEvent(new Event(AUTH_REQUIRED));
  return new Error(String(detail));
}

export async function call<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, {
    ...init,
    headers: { "Content-Type": "application/json", ...(init?.headers ?? {}) },
  });
  if (!res.ok) {
    const error = await failure(res);
    if (url.startsWith("/api/conversation?")) Object.assign(error, { status: res.status });
    throw error;
  }
  return res.status === 204 ? (undefined as T) : res.json();
}

export const post = <T>(url: string, body: unknown = {}) =>
  call<T>(url, { method: "POST", body: JSON.stringify(body) });

export const adopt = (id: string, content: string, send = false, viaChat = false, mentions: MentionRef[] = []) =>
  post<{ suggestion: Suggestion; delivery: string; detail: string }>(`/api/suggestions/${id}/adopt`, {
    content,
    send,
    via_chat: viaChat,
    mentions,
  });
export const fetchSendState = (signal?: AbortSignal) => call<SendState>("/api/send/status", { signal });
export const dismiss = (id: string) => post<Suggestion>(`/api/suggestions/${id}/dismiss`);
/** 已接住、等正式答复的这一轮不用再答复了（客户说好了、自己解决了，泡泡 #83）：建议卡收起，接住的记录不改 */
export const waive = (id: string) => post<Suggestion>(`/api/suggestions/${id}/waive`);
export const regenerate = (id: string) => post<Suggestion>(`/api/suggestions/${id}/regenerate`);
/** 发出的实质答复没用 AI 建议：点一下原因（null 撤销），每周复盘看 */
export const setUnusedReason = (id: string, reason: UnusedReason | null) =>
  post<Suggestion>(`/api/suggestions/${id}/unused-reason`, { reason });
/** 把「无需回复」改回待回复 */
export const reopen = (id: string) => post<Suggestion>(`/api/suggestions/${id}/reopen`);

/** 和 AI 对话润色回复的一条 */
export interface ChatTurn {
  id: string;
  role: "staff" | "ai";
  content: string;
  /** AI 给技术支持的一句说明，不发给客户 */
  note: string | null;
  operator: string | null;
  created_at: string;
}
export const fetchChat = (suggestionId: string) => call<ChatTurn[]>(`/api/suggestions/${suggestionId}/chat`);
export const sendChat = (suggestionId: string, content: string) =>
  post<ChatTurn[]>(`/api/suggestions/${suggestionId}/chat`, { content });

/** 企业微信单聊：客户和我方某个发送号的一对一私聊，在工作台里当成一个「群」处理，只能用这个号回复 */
export interface SingleChat {
  /** 我方号的企业微信 userid */
  account_id: string;
  /** 我方号的名字，如「平台-小数」 */
  account_name: string;
  /** 对方在这个号里显示的名字（备注，没有就是昵称），发送电脑靠它找人 */
  contact_name: string;
  /** 对方的公司（企业微信用户自带的，或这个号备注的企业），没有为空 */
  corp_name: string | null;
  /** wechat 微信用户 / wecom 别的企业的企业微信用户 / popo 私聊「有数支持」的公司同事（account_* 是这个公用账号） */
  contact_type: "wechat" | "wecom" | "popo";
}

export interface Group {
  unread_transfer?: string | null;
  starred?: boolean;
  channel: Channel;
  group_id: string;
  group_name: string | null;
  is_external_group: boolean;
  last_message_at: string;
  last_content: string;
  message_count: number;
  pending_count: number;
  /** 群负责人 */
  owner: StaffBrief | null;
  /** 混合群（有数/知数和数据中台都有）：可以按产品线分别设负责人 */
  mixed?: boolean;
  /** 混合群按产品线的负责人：bi 有数和知数 / ed 数据中台 */
  line_owners?: Partial<Record<"bi" | "ed", StaffBrief | null>>;
  /** 进行中的会话谁在处理：群里每个组（按群里有哪几组的发送号）各一人，BI 组又分技术支持和运维。空的是还没分给人 */
  handlers: Handler[];
  /** 有进行中的会话 */
  conversation_open: boolean;
  /** 没有进行中的会话时：最近一次会话什么时候、谁结束的 */
  ended_at?: string | null;
  ended_by?: string | null;
  /** 进行中的会话是技术支持主动发起的：谁发起的（客户先发的为空） */
  started_by?: string | null;
  /** 企业微信单聊（群为空） */
  single?: SingleChat | null;
}

export interface StaffBrief {
  id: string;
  name: string;
}

/** 正在处理会话的一个人：他负责哪个组那一份 */
export interface Handler extends StaffBrief {
  team_id?: string | null;
  team_name?: string | null;
  /** 分技术支持和运维的群里是哪一边；不分的为空 */
  side?: Side | null;
  assigned_at: string;
  /** 被点名请来协助的：不负责哪个组那一份，点结束只是自己退出 */
  assist?: boolean;
  /** 这一份原本该谁（这个组在这个群的负责人），只有看的人自己那一行有 */
  slot_owner?: StaffBrief | null;
}

export interface TeamBrief {
  id: string;
  name: string;
}

/** 回复里要真正 @ 的一个群成员（回复文字里写「@名字」） */
export interface MentionRef {
  user_id: string;
  name: string;
  kind: string;
}

/** 群里能 @ 的人 */
export interface Member {
  id: string;
  /** 群里显示的名字（群昵称优先），和企业微信 @ 列表里的一致 */
  name: string;
  kind: SenderKind;
  customer: boolean;
  last_spoke_at: string | null;
  /** 群里还有别人也叫这个名字 */
  duplicate: boolean;
  /** 同名的人里还有同一种来源的（都是微信用户等）：发送电脑分不清 */
  ambiguous?: boolean;
  /** 在这个群里说过几句 */
  said?: number | null;
  /** 同名时用来区分的：公司名、备注、微信名 */
  note?: string | null;
  /** 我方别的组用的企业微信号（如平台-小帆）：用它的组名 */
  account_team?: string | null;
}

export const fetchMembers = (channel: Channel, group_id: string) =>
  afterChat(channel, group_id).then(() =>
    call<Member[]>(`/api/conversation/members?${new URLSearchParams({ channel, group_id })}`));

export interface SendTask {
  id: string;
  suggestion_id: string | null;
  content: string;
  attachments: Attachment[];
  mentions?: MentionRef[];
  status: SendStatus;
  error: string | null;
  /** 钉钉、飞书发到一半失败：前面几段已经在群里了，重发只发剩下的 */
  partially_sent?: boolean;
  /** 发出去了，但有没做到的（如有人没 @ 上） */
  warning?: string | null;
  /** 实际发送（领取）的发送程序 */
  agent_id?: string | null;
  /** 由哪个号发：已领取的是实际发的，还在排队的是派给的 */
  agent_label?: string | null;
  assigned_agent?: string | null;
  /** 中途换过号的说明 */
  handoff?: string | null;
  created_by: string | null;
  created_at: string;
  finished_at: string | null;
  /** 撤回：等发送电脑来领 / 撤回中 / 已撤回 / 撤回了一部分 / 没撤回 */
  recall_status?: "queued" | "recalling" | "recalled" | "partial" | "failed" | null;
  recall_error?: string | null;
  recall_by?: string | null;
  /** 这之前能点撤回（企业微信的时限：24 小时） */
  recall_until?: string | null;
  /** 这条在聊天记录（会话存档）里对应的消息 */
  message_ids?: string[];
  /** 文字和每张图、每个文件都在聊天记录里对上了：显示在那条消息下面，不再单独显示一份 */
  landed?: boolean;
  /** 企微会话存档里已经对上的文件，按 attachments 的下标区分同名文件。 */
  archived_file_indexes?: number[];
  /** 引用回复的那条群消息 */
  quote?: QuoteBrief | null;
  /** native：在群里是真引用；text：渠道引用不了，在开头写明了引用的话；还没发出时为空 */
  quote_mode?: "native" | "text" | null;
  /** 能在渠道里直接改这条（钉钉、飞书文字消息的「重新编辑」） */
  can_edit?: boolean;
  /** 发出后最后一次直接改的时间和人 */
  edited_at?: string | null;
  edited_by?: string | null;
  /** 排给的是自己组用的号（会话页放右边）；只在会话页的 outbox 里有 */
  own_account?: boolean;
}

/** 引用的那条消息：谁、说了什么（摘要） */
export interface QuoteBrief {
  message_id: string;
  sender_name: string;
  summary: string;
  msg_type: string;
}

/** 一次结束会话的记录 */
export interface ConversationEnd {
  id: string;
  ended_by: string | null;
  ended_at: string;
  /** 随会话结束的未回复客户消息数 */
  closed_count: number;
}

/** 技术支持主动发起会话的记录 */
export interface ConversationStart {
  id: string;
  started_by: string;
  started_at: string;
}

/** 「我来接」：谁把会话从谁手里接了过来 */
export interface ConversationTakeover {
  id: string;
  by_name: string;
  from_name: string;
  at: string;
}

/** 技术支持和运维分工：有人被拉进来一起处理、或 AI 判断后转了过去 */
export interface ConversationJoin {
  id: string;
  /** 被拉进来（或转过去）的人 */
  staff_name: string;
  /** 谁拉的；为空是 AI */
  by_name: string | null;
  /** ai_add AI 拉进来一起处理 / ai_switch AI 判断是这边的问题，从原来的人转过来 / invite 同事拉进来（或自己加入） / assist 点名请来协助
   *  / away_switch 客户又发消息时原来的人不在，交给同组在线的人 / transfer 同事点「转给」（by_name 转的，from_name 原来的人）
   *  / leave 还有同事在处理时，staff_name 点「结束」只结束了自己那一份（team_name 那组的；reason 为 assist 是退出协助） */
  kind: "ai_add" | "ai_switch" | "invite" | "assist" | "away_switch" | "transfer" | "leave";
  /** 技术支持 / 运维这一边；按组拉人的是 team，组名在 team_name */
  side: Side | "team";
  team_name?: string | null;
  /** ai_switch、away_switch、transfer：原来处理的人 */
  from_name?: string | null;
  reason?: string | null;
  at: string;
}

/** 这个群分技术支持和运维：两边各是哪个组 */
export interface DutyPair {
  support: StaffBrief;
  ops: StaffBrief;
}

export interface Conversation {
  unread_transfer?: string | null;
  items: InboxItem[];
  has_more_before: boolean;
  has_more_after: boolean;
  outbox: SendTask[];
  /** 这个群最近的会话结束记录，从早到晚 */
  ends: ConversationEnd[];
  /** 这个群最近几次主动发起的会话，从早到晚 */
  starts?: ConversationStart[];
  /** 这个群最近几次「我来接」，从早到晚 */
  takeovers?: ConversationTakeover[];
  /** 技术支持和运维分工：拉人一起处理、AI 转过去的记录，从早到晚 */
  joins?: ConversationJoin[];
  /** 这个群分不分技术支持和运维（如 BI 组和 BI 运维组共用数帆小易）；不分为空 */
  duty_pair?: DutyPair | null;
  owner: StaffBrief | null;
  /** 正在处理的人，按分进来的先后 */
  handlers: Handler[];
  /** 这个群该各有一人处理的组（群里发送号归的组，分技术支持和运维的群再加运维组）：没人的可以「拉 X 一起处理」 */
  handler_teams?: TeamBrief[];
  conversation_open: boolean;
  /** 进行中的会话是谁主动发起的 */
  started_by?: string | null;
  /** 企业微信单聊（群为空） */
  single?: SingleChat | null;
}

export type GroupView = "todo" | "unassigned" | "all" | "starred";

/** 工作台有没有新变化（新消息、AI 建议、会话分配），版本号变了再去刷新列表和聊天记录 */
/** 后台有没有新变化：version 是全局的（群列表用）；带上正开着的群时另给 group，只有这个群变了才变 */
export const fetchUpdates = (group?: { channel: Channel; group_id: string } | null, signal?: AbortSignal) =>
  call<{ version: string; group?: string }>(
    group ? `/api/updates?${new URLSearchParams({ channel: group.channel, group_id: group.group_id })}` : "/api/updates", { signal },
  );

/** 新消息提醒的一条：分给我的会话里客户的新消息、新转给我的会话、我手上被别人接走的会话；管理员另有等他分配的会话里的新消息 */
export interface AlertItem {
  id: string;
  kind: "message" | "assigned" | "unassigned" | "taken";
  channel: Channel;
  group_id: string;
  group_name: string | null;
  sender_name: string | null;
  preview: string;
  at: string;
}

/** 不带 after 只拿现在的时间作起点；带上次的 now 拿这之后要提醒的 */
export const fetchAlerts = (after?: string) =>
  call<{ now: string; items: AlertItem[] }>(`/api/alerts${after ? `?${new URLSearchParams({ after })}` : ""}`);

export function fetchGroups(view: GroupView = "all", page?: { offset: number; limit: number; q: string }): Promise<Group[]> {
  const params = new URLSearchParams({ view });
  if (page) {
    if (page.q) params.set("q", page.q);
    params.set("offset", String(page.offset));
    params.set("limit", String(page.limit));
  }
  return call(`/api/groups?${params}`);
}

export const readTransfer = (id: string) =>
  post<void>(`/api/conversations/transfer-read/${encodeURIComponent(id)}`);

export const setGroupStar = (channel: Channel, group_id: string, starred: boolean) =>
  call<{ starred: boolean }>("/api/groups/star", {
    method: "PUT", body: JSON.stringify({ channel, group_id, starred }),
  });

/** 发起会话时选群：工作台里所有的群（不只分给自己的），带负责人、谁在处理、上次什么时候结束 */
export interface DirectoryGroup {
  channel: Channel;
  group_id: string;
  group_name: string | null;
  is_external_group: boolean;
  /** 还没在工作台聊过的企业微信好友为空 */
  last_message_at: string | null;
  owner: StaffBrief | null;
  handlers: Handler[];
  conversation_open: boolean;
  ended_at?: string | null;
  ended_by?: string | null;
  /** 企业微信单聊（群为空） */
  single?: SingleChat | null;
  /** 发送号里还没在工作台聊过的企业微信好友：什么时候加的好友 */
  friend_since?: string | null;
  /** 同一个号里有别的好友显示成同一个名字：工作台没法自动发 */
  name_clash?: boolean;
  /** 单聊、好友：对上的客户简称 */
  customer?: string | null;
  /** 单聊、好友：像好几家客户时的候选 */
  customer_candidates?: string[];
  /** 好友：在哪些企业微信群里（群名，最近有消息的在前） */
  friend_groups?: string[];
}

/** 发起会话里列哪些：全部 / 工作台里有聊天记录的群和单聊 / 还没聊过的微信好友 */
export type DirectoryKind = "all" | "group" | "friend";

/** 正在处理这个群的人里有没有我（群里几个组的号都在时每组一人） */
export const handledBy = (g: { handlers?: Handler[] | null }, id: string) => !!g.handlers?.some((h) => h.id === id);

export function fetchGroupDirectory(q: string, kind: DirectoryKind = "all"): Promise<DirectoryGroup[]> {
  return call(`/api/groups/directory?${new URLSearchParams({ q, kind })}`);
}

/** 主动发起会话：群里没有进行中的会话就开一个归自己；有、但还没分给人的，接过来 */
export function startConversation(channel: Channel, groupId: string): Promise<ConversationStart> {
  return call("/api/conversations/start", { method: "POST", body: JSON.stringify({ channel, group_id: groupId }) });
}

/** 「我来接」：把别人手上进行中的会话直接接过来，返回原来处理的人（本来就是自己的、没分给人的为空） */
export const takeOverConversation = (channel: Channel, group_id: string) =>
  post<{ previous: StaffBrief | null }>("/api/conversations/take-over", { channel, group_id });

/** 「拉 X 组一起处理」：那个组在这个群的负责人在线给他，不在线给同组在线的；staff_id 指定人（自己加入时是自己）。返回被拉进来的人 */
export const inviteToConversation = (channel: Channel, group_id: string, team_id: string, staff_id?: string) =>
  post<StaffBrief>("/api/conversations/invite", { channel, group_id, team_id, ...(staff_id ? { staff_id } : {}) });

/** 点名请一位同事协助（像七鱼的申请协助）：自己照常处理，对方进来一起看、能帮着回 */
export const assistConversation = (channel: Channel, group_id: string, staff_id: string) =>
  post<StaffBrief>("/api/conversations/assist", { channel, group_id, staff_id });

/** 两边都要的一轮，对方回过了：我这边不用回了 */
export const markSideDone = (suggestionId: string) => post<Suggestion>(`/api/suggestions/${suggestionId}/side-done`);

export interface GroupNameResult {
  channel: Channel;
  group_id: string;
  name: string;
  duplicate: boolean;
}

/** 手动填写群名（企业微信查不到外部群群名时用），要和企业微信里显示的群名一致 */
export const setGroupName = (channel: Channel, group_id: string, name: string) =>
  call<GroupNameResult>("/api/groups/name", { method: "PUT", body: JSON.stringify({ channel, group_id, name }) });

export interface DocImage {
  url: string;
  /** 图所在的段落标题 */
  section: string;
  /** 对应参考知识的编号，如 K2 */
  ref: string;
  doc_title: string;
  doc_url: string | null;
}

/** 把建议卡上的文档截图存成附件（后台去公开帮助文档下载），好随回复一起发 */
export const attachFromUrl = (url: string) => post<Attachment>("/api/attachments/from-url", { url });

/** recognize：建工单附的截图，后台先识别出文字给 AI 整理用 */
export async function uploadAttachment(file: File, recognize = false): Promise<Attachment> {
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(`/api/attachments${recognize ? "?recognize=true" : ""}`, { method: "POST", body: form });
  if (!res.ok) throw await failure(res);
  return res.json();
}

export const sendToGroup = (body: {
  channel: Channel;
  group_id: string;
  content: string;
  attachment_ids: string[];
  suggestion_id: string | null;
  via_chat?: boolean;
  mentions?: MentionRef[];
  /** 同事同意改用的别组的号 */
  agent_id?: string | null;
  /** 引用回复：要引用的那条群消息 */
  quote_message_id?: string | null;
}, onWait?: () => void) => sendRetrying(body, onWait);

const SEND_WAIT_MS = 40_000;
/**
 * 点发送碰上后台换版重启（一般 10 秒内）：只是这几秒连不上（网页服务器回 502/503/504，或整个连不上），
 * 隔 2 秒自动再发，最多等 40 秒，第一次等的时候 onWait 提示一下。重发时带 retry：上一次其实已收下、
 * 只是回执路上断了的，后台认出来不再建第二条（12-18 17:32 换版时点发送报「后台连不上」，要同事自己再点）。
 */
async function sendRetrying(body: object, onWait?: () => void): Promise<SendTask> {
  const deadline = Date.now() + SEND_WAIT_MS;
  for (let attempt = 0; ; attempt++) {
    let res: Response | null = null;
    try {
      res = await fetch("/api/conversations/send", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(attempt ? { ...body, retry: true } : body),
      });
    } catch {
      res = null; // 整个连不上（网页服务器也在换）
    }
    const down = res === null || res.status === 502 || res.status === 503 || res.status === 504;
    if (down && Date.now() < deadline) {
      if (attempt === 0) onWait?.();
      await new Promise((r) => window.setTimeout(r, 2000));
      continue;
    }
    if (res === null) throw new Error("工作台后台暂时连不上，请稍后再试");
    if (!res.ok) throw await failure(res);
    return res.json();
  }
}

export const fetchSendRoute = (channel: Channel, group_id: string) =>
  afterChat(channel, group_id).then(() =>
    call<SendRoute>(`/api/send/route?channel=${channel}&group_id=${encodeURIComponent(group_id)}`));
/** 管理员：指定这个群这个组的主发送号（agent_id 为 null 是恢复自动） */
export const setSendRoute = (channel: Channel, group_id: string, team_id: string | null, agent_id: string | null) =>
  call<void>("/api/send/route", { method: "PUT", body: JSON.stringify({ channel, group_id, team_id, agent_id }) });
export const fetchSendAgents = () => call<SendAgent[]>("/api/send/agents");
export const editSendAgent = (
  agent_id: string,
  body: { account_id?: string | null; team_id?: string | null; takes_groups?: boolean; holder_id?: string | null },
) =>
  call<SendAgent>(`/api/send/agents/${encodeURIComponent(agent_id)}`, { method: "PATCH", body: JSON.stringify(body) });
export const removeSendAgent = (agent_id: string) =>
  call<void>(`/api/send/agents/${encodeURIComponent(agent_id)}`, { method: "DELETE" });
/** 会话存档里出现过的本企业员工号，给「这台电脑登录的是哪个号」下拉用 */
export const fetchSendAccounts = () =>
  call<{ account_id: string; name: string | null; last_seen: string | null }[]>("/api/send/accounts");

/** 结束会话：没回复的客户消息不再算待处理，客户再发消息时重新回到待处理 */
export const endConversation = (channel: Channel, group_id: string) =>
  post<Omit<ConversationEnd, "ended_at"> & { ended_at: string | null; handed_to?: string | null }>(
    "/api/conversations/end",
    { channel, group_id },
  );

export const resendTask = (id: string, agentId?: string) =>
  post<SendTask>(`/api/send-tasks/${id}/resend`, agentId ? { agent_id: agentId } : {});
export const cancelTask = (id: string) => post<SendTask>(`/api/send-tasks/${id}/cancel`);
export const dismissTask = (id: string) => post<SendTask>(`/api/send-tasks/${id}/mark-manual-sent`);
/** 撤回已发出的消息（发这条的人和管理员才能点），由发出它的发送电脑在企业微信里右键撤回 */
export const recallTask = (id: string) => post<SendTask>(`/api/send-tasks/${id}/recall`);
/** 直接改已发出的钉钉、飞书文字消息（「重新编辑」），群里那条就地改掉 */
export const editSentTask = (id: string, content: string, mentions: MentionRef[]) =>
  post<SendTask>(`/api/send-tasks/${id}/edit`, { content, mentions });
export const fetchMedia = (messageId: string) => post<Message>(`/api/messages/${messageId}/fetch-media`);

export function fetchConversation(
  channel: Channel,
  groupId: string,
  /** older：和 anchor 一起用，取它之前的几条（默认 limit 的一半），其余都取它之后的 */
  opts: { before?: string; after?: string; anchor?: string; limit?: number; older?: number; signal?: AbortSignal } = {},
): Promise<Conversation> {
  const qs = new URLSearchParams({ channel, group_id: groupId, limit: String(opts.limit ?? 50) });
  for (const k of ["before", "after", "anchor"] as const) if (opts[k]) qs.set(k, opts[k]!);
  if (opts.older !== undefined) qs.set("older", String(opts.older));
  return call(`/api/conversation?${qs}`, { signal: opts.signal });
}

/** 群里说过话的人（查找聊天记录时按人筛） */
export interface SenderOption {
  sender_id: string;
  name: string;
  count: number;
}

export interface ConversationSearch {
  /** 查到的消息，从新到旧 */
  hits: Message[];
  /** 还有更早的没列出来 */
  has_more: boolean;
  senders: SenderOption[];
}

/** 在一个群的聊天记录里查找：关键字、谁说的、哪几天（北京时间的日期 YYYY-MM-DD）。一个条件都没给时只返回说过话的人 */
export function searchConversation(
  channel: Channel,
  groupId: string,
  opts: { q?: string; sender_id?: string; start?: string; end?: string } = {},
): Promise<ConversationSearch> {
  const qs = new URLSearchParams({ channel, group_id: groupId });
  for (const k of ["q", "sender_id", "start", "end"] as const) if (opts[k]) qs.set(k, opts[k]!);
  return call(`/api/conversation/search?${qs}`);
}

// ---------- 登录、成员 ----------

/** developer：开发，只看运营看板，不接会话、不接工单 */
export type Role = "admin" | "support" | "developer";
export type StaffStatus = "online" | "away";

export const ROLE_LABEL: Record<Role, string> = { admin: "管理员", support: "技术支持", developer: "开发" };

export interface Team {
  id: string;
  name: string;
  /** 组长：组里工单超时时提醒他（没设就提醒管理员）；运维搭档组的组长还是所有群默认的运维负责人 */
  lead_id?: string | null;
  lead_name?: string | null;
  /** 这个组是哪个组的运维搭档：共用那个组的发送号，那个组的群里 AI 判断是运维的问题分给本组 */
  ops_for_team_id?: string | null;
  ops_for_team_name?: string | null;
  /** 泡泡（内部问题）负责人：这条产品线的泡泡会话、工单默认给他 */
  popo_owner_id?: string | null;
  popo_owner_name?: string | null;
  /** 对应的产品线；运维、开发这类组没有，不能设泡泡负责人 */
  line?: "bi" | "ed" | null;
  /** 「开发」组：不接群，选组长、运维搭档、发送号的组时不列出 */
  is_dev?: boolean;
}

export interface Staff {
  id: string;
  name: string;
  username: string;
  role: Role;
  team: Team | null;
  active: boolean;
  status: StaffStatus;
  /** 设成在线，并且最近打开着工作台 */
  online: boolean;
  last_seen: string | null;
  /** 手上进行中的会话数 */
  open_count: number;
  /** 今天在值班排班上（数据中台技术支持班、运维班） */
  on_duty?: boolean;
  /** 设过密码（只在没配单点登录、或应急打开账号密码登录时有用） */
  has_password: boolean;
  /** 邮箱（公司或外包）：提 EP、泡泡通知都靠它 */
  email?: string | null;
  /** 绑定的公司账号（邮箱前缀），绑定后能用网易账号登录 */
  sso_subject: string | null;
}

export interface AuthState {
  needs_setup: boolean;
  /** 配好了公司单点登录，登录页显示「用网易账号登录」 */
  sso_enabled: boolean;
  /** 「用网易账号登录」按钮的地址（和登记的回调地址同一个网址，浏览器直接跳过去） */
  sso_login_url: string | null;
  /** 退出工作台后要跳去退出公司登录的地址（站点设了跳过二步确认时才有） */
  sso_logout_url: string | null;
  /** 能用工作台账号密码登录：配了单点登录后只在公司登录出故障、服务器上打开应急开关时才是 true */
  password_login: boolean;
}

/** 用公司账号登录过、或管理员绑定过的账号 */
export interface SsoAccount {
  subject: string;
  fullname: string | null;
  email: string | null;
  staff_id: string | null;
  staff_name: string | null;
  /** 没绑定时，姓名一样、还没绑定公司账号的成员 */
  suggested_staff_id: string | null;
  last_login_at: string | null;
}

const put = <T>(url: string, body: unknown) => call<T>(url, { method: "PUT", body: JSON.stringify(body) });

export const fetchAuthState = () => call<AuthState>("/api/auth/state");
export const fetchMe = () => call<Staff>("/api/auth/me");
export const login = (username: string, password: string) => post<Staff>("/api/auth/login", { username, password });
export const setupAdmin = (body: { name: string; username: string; password: string }) =>
  post<Staff>("/api/auth/setup", body);
export const logout = () => post<void>("/api/auth/logout");
export const setMyStatus = (status: StaffStatus) => put<Staff>("/api/auth/me/status", { status });
export const changePassword = (old_password: string, new_password: string) =>
  put<void>("/api/auth/me/password", { old_password, new_password });

export const fetchSsoAccounts = () => call<SsoAccount[]>("/api/sso/accounts");
/** 把公司账号绑定到成员；staffId 为 null 表示解除绑定 */
export const bindSsoAccount = (subject: string, staffId: string | null) =>
  put<SsoAccount>(`/api/sso/accounts/${encodeURIComponent(subject)}`, { staff_id: staffId });
export const createStaffForSsoAccount = (subject: string) =>
  post<SsoAccount>(`/api/sso/accounts/${encodeURIComponent(subject)}/staff`);
export const dismissSsoAccount = (subject: string) =>
  call<void>(`/api/sso/accounts/${encodeURIComponent(subject)}`, { method: "DELETE" });

export const fetchTeams = () => call<Team[]>("/api/teams");
export const addTeam = (name: string) => post<Team>("/api/teams", { name });
export const fetchStaff = () => call<Staff[]>("/api/staff");
export const setTeamLead = (teamId: string, lead_id: string | null) =>
  call<Team>(`/api/teams/${teamId}`, { method: "PATCH", body: JSON.stringify({ lead_id }) });
export const setTeamOpsFor = (teamId: string, ops_for_team_id: string | null) =>
  call<Team>(`/api/teams/${teamId}`, { method: "PATCH", body: JSON.stringify({ ops_for_team_id }) });
export const setTeamPopoOwner = (teamId: string, popo_owner_id: string | null) =>
  call<Team>(`/api/teams/${teamId}`, { method: "PATCH", body: JSON.stringify({ popo_owner_id }) });
export const addStaff = (body: { name: string; username: string; password?: string; role: Role; team_id: string | null; email?: string | null }) =>
  post<Staff>("/api/staff", body);
export const editStaff = (
  id: string,
  body: Partial<{ name: string; role: Role; team_id: string; clear_team: boolean; active: boolean; password: string; email: string }>,
) => call<Staff>(`/api/staff/${id}`, { method: "PATCH", body: JSON.stringify(body) });

// ---------- 同事的个人微信（管理员）：名单上的外部账号按我方处理 ----------

export interface ColleagueAccount {
  channel: Channel;
  sender_id: string;
  name: string;
  added_by: string | null;
  created_at: string;
  /** false：管理员认定不是同事，按客户处理 */
  is_colleague: boolean;
  /** manual 人工标的 / auto 自动认出的 */
  source: "manual" | "auto";
  /** 自动认出的依据 */
  reason: string | null;
}

export interface ColleagueCandidate {
  channel: Channel;
  sender_id: string;
  name: string;
  /** 在几个客户群里说过话 */
  groups: number;
  /** 这些群是几家客户的 */
  customers: number;
  messages: number;
  last_at: string | null;
  reason: string;
}

export const fetchColleagues = () => call<ColleagueAccount[]>("/api/colleague-accounts");
export const fetchColleagueCandidates = () => call<ColleagueCandidate[]>("/api/colleague-accounts/candidates");
export const addColleague = (channel: Channel, sender_id: string, name = "") =>
  post<{ account: ColleagueAccount; closed: number }>("/api/colleague-accounts", { channel, sender_id, name });
export const markNotColleague = (channel: Channel, sender_id: string, name = "") =>
  post<ColleagueAccount>("/api/colleague-accounts/not-colleague", { channel, sender_id, name });
/** 飞书只给打码名（「用户481061」）、泡泡只有邮箱前缀的人，管理员填真名；之前的消息一起改好 */
export const setSenderAlias = (channel: Channel, sender_id: string, name: string) =>
  post<{ name: string; masked: string | null; changed: number }>("/api/sender-aliases", { channel, sender_id, name });
/** 飞书给的打码名：跨企业、对方企业不让应用看成员姓名时，飞书只给「用户」加一串数字 */
export const isMaskedName = (name: string | null | undefined) => !!name && /^用户\d{4,}$/.test(name.trim());
/** 泡泡事件里只有发送人邮箱、没有名字：没填过真名的同事显示成邮箱前缀 */
export const isPopoBareName = (m: Pick<Message, "sender_name" | "sender_id">) =>
  !m.sender_name || m.sender_name.trim().toLowerCase() === m.sender_id.split("@")[0].toLowerCase();
/** 渠道没给真名、管理员可以填一个：飞书的打码名，泡泡只有邮箱前缀的人 */
export const needsRealName = (m: Pick<Message, "channel" | "sender_name" | "sender_id" | "sender_kind">) =>
  m.channel === "feishu" ? isMaskedName(m.sender_name) : m.channel === "popo" ? m.sender_kind === "corp" && isPopoBareName(m) : false;
export const removeColleague = (channel: Channel, sender_id: string) =>
  call<void>(`/api/colleague-accounts/${channel}/${encodeURIComponent(sender_id)}`, { method: "DELETE" });

/** 指定或取消群负责人（管理员） */
export const setGroupOwner = (channel: Channel, group_id: string, owner_id: string | null) =>
  put<void>("/api/groups/owner", { channel, group_id, owner_id });
/** 混合群按产品线指定负责人（知识库按它分给人审核）；owner_id 为空表示取消、回到群负责人 */
export const setLineOwner = (channel: Channel, group_id: string, line: "bi" | "ed", owner_id: string | null) =>
  put<void>("/api/groups/line-owner", { channel, group_id, line, owner_id });

// ---------- 产品（有数 / 知数 / 数据中台）：查哪个产品的知识 ----------

export type ProductCode = "bi" | "zs" | "ed";
export type ProductSource = "manual" | "group" | "ai" | "all" | "override";
export const PRODUCT_LABEL: Record<ProductCode, string> = { bi: "有数", zs: "知数", ed: "中台" };
export const PRODUCT_CODES: ProductCode[] = ["bi", "zs", "ed"];
export const productLabel = (codes: ProductCode[] | null | undefined) =>
  (codes ?? []).map((c) => PRODUCT_LABEL[c] ?? c).join("、");

export interface GroupProduct {
  channel: Channel;
  group_id: string;
  group_name: string | null;
  /** 群名里带的产品标记 */
  by_name: ProductCode[];
  /** 管理员指定的产品 */
  manual: ProductCode[] | null;
  /** 现在怎么定：manual 指定 / group 按群名 / ai 每轮由 AI 判断 */
  effective: "manual" | "group" | "ai";
  /** 群名一个产品都不带，建议指定 */
  needs_setting: boolean;
  recommend: ProductCode[];
  recommend_basis: string;
  ai_stats: Partial<Record<ProductCode, number>>;
  owner: string | null;
  owner_team: string | null;
  customer: string | null;
  last_message_at: string | null;
  updated_by: string | null;
}

export const fetchGroupProducts = () => call<GroupProduct[]>("/api/groups/products");
export const setGroupProduct = (channel: Channel, group_id: string, products: ProductCode[] | null) =>
  put<void>("/api/groups/product", { channel, group_id, products });
/** 建议卡上改这条建议查知识的产品，按新产品重新生成 */
export const setSuggestionProduct = (id: string, products: ProductCode[]) =>
  post<Suggestion>(`/api/suggestions/${id}/product`, { products });

/** 把进行中的会话转给同事：处理人转的是自己那一份；好几个人在处理时管理员用 from_staff_id 指定转走谁的那一份 */
export const assignConversation = (channel: Channel, group_id: string, staff_id: string, from_staff_id?: string) =>
  post<StaffBrief>("/api/conversations/assign", { channel, group_id, staff_id, ...(from_staff_id ? { from_staff_id } : {}) });

// ---------- 候选知识 ----------

export type Branch = "有数" | "知数" | "数据中台" | "通用";
export type KnowledgeKind = "how_to" | "fact" | "troubleshoot" | "not_supported";
export const KIND_LABEL: Record<KnowledgeKind, string> = {
  how_to: "操作做法",
  fact: "结论说明",
  troubleshoot: "排查处理",
  not_supported: "不支持及替代",
};

export interface Candidate {
  id: string;
  /** 旧纠错卡导入的候选没有对应的建议，为 null */
  suggestion_id: string | null;
  status: CandidateStatus;
  title: string;
  question: string;
  answer: string;
  branch: Branch;
  kind: KnowledgeKind;
  module: string;
  /** AI 判断是否通用的依据 */
  reason: string | null;
  customer_question: string;
  /** 客户实际收到的回复 */
  customer_reply: string;
  ai_suggestion: string | null;
  group_name: string | null;
  author: string | null;
  confirmed_by: string | null;
  confirmed_at: string | null;
  reviewer: string | null;
  reviewed_at: string | null;
  review_note: string | null;
  updated_by: string | null;
  /** 写入售后数字人的纠错卡编号；知数暂不支持写入 */
  card_id: string | null;
  synced_version: string | null;
  synced_status: string | null;
  synced_at: string | null;
  created_at: string;
  auto_state?: AutoState | null;
  /** 转人工的原因 */
  auto_flags?: AutoFlag[] | null;
  /** 自动审核的依据：AI 的理由、客户后续反应、下架原因 */
  auto_note?: string | null;
  /** 冲突或重复的已有知识 */
  auto_related?: { kind: string; id: string; title: string; answer: string; relation: string } | null;
  /** 观察到什么时候，到时客户没再追问就自动收录 */
  auto_due_at?: string | null;
  /** 分给谁审核：转给的人 > 回复的技术支持 > 来源群（混合群按产品线）的负责人 */
  assignee?: string | null;
  assignee_id?: string | null;
  /** 谁转给现在这位审核的 */
  review_assigned_by?: string | null;
  review_assigned_at?: string | null;
  channel: Channel | null;
  group_id: string | null;
  message_id: string | null;
  /** 结案的工单整理出来的知识 */
  ticket_id?: string | null;
  ticket_number?: string | null;
}

export type CandidateView = "proposed" | "pending" | "approved" | "rejected" | "skipped";

export interface CandidateEdit {
  title?: string;
  question?: string;
  answer?: string;
  branch?: Branch;
  kind?: KnowledgeKind;
  module?: string;
  note?: string;
}

export const CANDIDATE_PAGE_SIZE = 100;
export function fetchCandidates(view: CandidateView, author?: string, all = false, page = 0): Promise<Candidate[]> {
  const qs = new URLSearchParams({ view });
  if (author) qs.set("author", author);
  if (view === "pending") {
    qs.set("review_scope", all ? "all" : "inbox");
    qs.set("limit", String(CANDIDATE_PAGE_SIZE));
    qs.set("offset", String(CANDIDATE_PAGE_SIZE * page));
  }
  return call(`/api/candidates?${qs}`);
}
/** 知识库角标：等我确认的（早期版本）、等我审核的；观察中、自动收录的条数 */
export const fetchCandidateCounts = () =>
  call<{
    mine: number;
    pending: number;
    bi_direct?: number | null;
    bi_unassigned?: number | null;
    by_status: Record<string, number>;
    observing?: number;
    auto?: number;
    /** 最早一条待审核的时间 */
    pending_oldest_at?: string | null;
    /** 待审核积压：超过 20 条，或最早一条放了 48 小时以上 */
    pending_overdue?: boolean;
  }>("/api/candidates/counts?review_scope=inbox");
export const candidateAction = (
  id: string,
  action: "confirm" | "decline" | "approve" | "reject" | "retire",
  edit: CandidateEdit = {},
) => post<Candidate>(`/api/candidates/${id}/${action}`, edit);

/** 转给别人审：分给自己的（或管理员）转给任一在用的技术支持，对方泡泡收到提醒 */
export const assignCandidateReviewer = (id: string, staffId: string) =>
  post<Candidate>(`/api/candidates/${id}/assign`, { staff_id: staffId });

// ---------- 待补知识 ----------

export type GapState = "todo" | "filled" | "skipped";
export type GapView = GapState | "all";

/** AI 没答上的一轮客户问题 */
export interface Gap {
  suggestion_id: string;
  message_id: string;
  channel: Channel;
  group_id: string;
  group_name: string | null;
  /** 这一轮客户的原话 */
  customer_text: string;
  /** AI 结合上下文补全的问题 */
  question: string | null;
  ai_suggestion: string | null;
  can_answer: boolean | null;
  ai_reason: string | null;
  knowledge_found: number;
  knowledge_cited: number;
  /** 知识库没查成或没查的原因 */
  knowledge_problem: string | null;
  status: SuggestionStatus;
  final_content: string | null;
  handled_by: string | null;
  note: string | null;
  missed: Missed;
  missed_by: string | null;
  missed_at: string;
  candidate: { id: string; status: CandidateStatus; question: string } | null;
  /** todo 待补 / filled 已补上（整理的知识审核通过）/ skipped 不用补（个案、无需回复） */
  state: GapState;
  reply_kind?: ReplyKind | null;
  same_meaning?: boolean | null;
  unused_reason?: UnusedReason | null;
  short_reply?: string | null;
  confidence?: "high" | "medium" | "low" | null;
}
/** 每周清单：hedged AI 说要确认、同事直接答了（收进知识）；regret AI 有把握却没用上（复盘） */
export type GapKind = "all" | "hedged" | "regret";
export const fetchGaps = (view: GapView, kind: GapKind = "all", days?: number) =>
  call<{ items: Gap[]; counts: Record<GapState, number> }>(
    `/api/gaps?view=${view}${kind !== "all" ? `&kind=${kind}` : ""}${days ? `&days=${days}` : ""}`,
  );
/** 「值得收」：把同事这次的答复直接收成待审核的知识，照常走审核 */
export const harvestGap = (suggestionId: string) => post<Gap>(`/api/gaps/${suggestionId}/harvest`);

// ---------- 采纳统计 ----------

export interface AdoptionRow {
  operator: string;
  replied: number;
  /** 新口径（老后台没有）：AI 写好了建议的正式答复、其中用了 AI 建议的 */
  answers?: number;
  adopted?: number;
  /** 接住（收到、好的）、先稳住（稍等）、追问信息：不拿来和 AI 建议比 */
  ack?: number;
  hold?: number;
  ask?: number;
  /** 正式答复发出时 AI 还没写好 */
  late?: number;
  exact: number;
  minor: number;
  major: number;
  unused: number;
  via_chat: number;
  /** AI 没答上（大改、自己写、转给同事求助） */
  missed: number;
  dismissed: number;
  knowledge_submitted: number;
  knowledge_approved: number;
  reviews: number;
}
export interface AdoptionWeek {
  /** 这周周一 YYYY-MM-DD */
  week: string;
  total: AdoptionRow;
  people: AdoptionRow[];
}
export const fetchAdoptionStats = (weeks = 8) => call<{ weeks: AdoptionWeek[] }>(`/api/stats/adoption?weeks=${weeks}`);

// ---------- 回复建议评测 ----------

/** 分块：分数按块分开算，数据中台的知识还没接进售后数字人时单独看 */
export type EvalArea = "BI+知数" | "数据中台" | "通用";
export const EVAL_AREAS: EvalArea[] = ["BI+知数", "数据中台", "通用"];

export interface EvalSet {
  name: string;
  total: number;
  areas: Partial<Record<EvalArea, number>>;
  kinds: Record<string, number>;
  updated_at: string | null;
  /** 标了待复核、暂不参与评测的题 */
  reviewing: number;
  /** 当前版本号：题库每次新增或淘汰题记一版；没有记录时为空 */
  version?: number | null;
  /** 后台自动维护的滚动题库（每天补题、总量封顶、每周自动评测） */
  rolling?: boolean;
  /** 滚动题库每块最多几道 */
  caps?: Partial<Record<EvalArea, number>> | null;
  /** 滚动题库上次补题的时间 */
  last_refresh_at?: string | null;
  schedule?: EvalSchedule | null;
  /** 在用的题按来源计数：import 文件导入 / seed 初始化时复制 / auto 自动补题 */
  sources?: Partial<Record<EvalSource, number>>;
}

export type EvalSource = "import" | "seed" | "auto";

export interface EvalSchedule {
  /** 每天北京时间几点补题 */
  refresh_hour: number;
  /** 每周几（0 = 周一）几点自动评测 */
  weekly_weekday: number;
  weekly_hour: number;
  refresh_enabled: boolean;
  weekly_enabled: boolean;
}

/** 题库的一版：这次加了、淘汰了哪些题 */
export interface EvalSetVersion {
  version: number;
  created_at: string;
  /** 自动补题 / 初始化 / 导入的管理员 */
  by: string;
  added: number;
  retired: number;
  total: number;
  areas: Partial<Record<EvalArea, number>>;
  note: string | null;
  changes: { code: string; area: EvalArea; action: "added" | "retired"; reason: string | null; question: string }[] | null;
}

/** 得分趋势里的一轮（跑了全部分块、已结束的） */
export interface EvalTrendPoint {
  run_id: string;
  started_at: string;
  started_by: string | null;
  set_version: number | null;
  model: string | null;
  note: string | null;
  total: number;
  done: number;
  passed: number;
  areas: { area: EvalArea; done: number; passed: number }[];
}

export interface EvalRefreshResult {
  version: number | null;
  added: { code: string; question: string }[];
  retired: { code: string; question: string }[];
  duplicate: number;
  skipped: number;
  pending: number;
}

export interface EvalBucket {
  area: EvalArea;
  kind: string | null;
  total: number;
  done: number;
  passed: number;
  errors: number;
  /** 打分没成功的 */
  unjudged: number;
  /** 带依据文档的题数、检索查到依据的题数 */
  retrieval_total: number;
  retrieval_hit: number;
  /** 对 / 部分对 / 错 / 没答上；是否需要回复题为 判断对 / 判断错 */
  verdicts: Record<string, number>;
}

export type EvalStatus = "running" | "stopping" | "stopped" | "done";

export interface EvalRun {
  id: string;
  set_name: string;
  areas: EvalArea[] | null;
  status: EvalStatus;
  total: number;
  done: number;
  started_by: string | null;
  started_at: string;
  finished_at: string | null;
  model: string | null;
  note: string | null;
  /** 跑的是题库第几版 */
  set_version?: number | null;
  summary: EvalBucket[];
}

export interface EvalRunDetail extends EvalRun {
  kinds: EvalBucket[];
  previous: { run_id: string; started_at: string; summary: EvalBucket[]; better: number; worse: number } | null;
}

export interface EvalResult {
  /** AI 结合上下文补全的问题（多轮对话题才有，和题目原文不同时显示） */
  understood_question?: string | null;
  case_id: string;
  code: string;
  kind: string;
  area: EvalArea;
  branch: string;
  question: string;
  context: string;
  expected: string;
  must_not: string;
  reference: string;
  expect_reply: boolean | null;
  data: {
    source?: string; signal?: string; basis?: string[]; alt_questions?: string[]; audience?: string; card?: string;
    /** 自动补题：知识库里整理后的通用答案、知识标题 */
    general_answer?: string; knowledge_title?: string;
  } | null;
  /** 题目来源：import 文件导入 / seed 初始化时复制 / auto 自动补题 */
  source?: EvalSource;
  /** 题目进这个题库的时间 */
  added_at?: string | null;
  done: boolean;
  error: string | null;
  reply: string | null;
  can_answer: boolean | null;
  confidence: string | null;
  needs_reply: boolean | null;
  reason: string | null;
  knowledge: KnowledgeRef[] | null;
  knowledge_error: string | null;
  retrieval_rank: number | null;
  has_expected_docs: boolean;
  verdict: string | null;
  verdict_reason: string | null;
  passed: boolean | null;
  previous_passed: boolean | null;
  seconds: number | null;
}

export const fetchEvalSets = () => call<EvalSet[]>("/api/eval/sets");
export const fetchEvalRuns = () => call<EvalRun[]>("/api/eval/runs");
export const fetchEvalRun = (id: string) => call<EvalRunDetail>(`/api/eval/runs/${id}`);
export const fetchEvalResults = (id: string) => call<EvalResult[]>(`/api/eval/runs/${id}/results`);
export const startEval = (set_name: string, areas: EvalArea[] | null, note: string) =>
  post<EvalRun>("/api/eval/runs", { set_name, areas, note: note || null });
export const stopEval = (id: string) => post<EvalRun>(`/api/eval/runs/${id}/stop`);
export const fetchEvalVersions = (name: string, limit = 30) =>
  call<EvalSetVersion[]>(`/api/eval/sets/${encodeURIComponent(name)}/versions?limit=${limit}`);
export const fetchEvalTrend = (name: string, limit = 26) =>
  call<EvalTrendPoint[]>(`/api/eval/trend?set_name=${encodeURIComponent(name)}&limit=${limit}`);
export const refreshEvalSet = (name: string) => post<EvalRefreshResult>(`/api/eval/sets/${encodeURIComponent(name)}/refresh`);

export async function importEvalSet(name: string, file: File) {
  const form = new FormData();
  form.append("file", file);
  const res = await fetch(`/api/eval/sets/${encodeURIComponent(name)}/import`, { method: "POST", body: form });
  if (!res.ok) throw await failure(res);
  return (await res.json()) as { name: string; added: number; updated: number; retired: number; reviewing: number };
}

// ---------- 客户档案 ----------

export interface CustomerEnvInstance {
  /** 生产、测试，或运维门户里起的环境名 */
  env: string;
  version: string | null;
  /** 运维门户里确认版本的日期 */
  confirmed_at: string | null;
}

export interface CustomerEnv {
  /** 有数BI / 知数 / 指标平台 / 数据中台 */
  product: string;
  tech_support: string | null;
  ops_support: string | null;
  /** 技术支持、运维来自哪里：任务表 / 运维门户 */
  tech_source?: string | null;
  ops_source?: string | null;
  instances: CustomerEnvInstance[];
}

export interface CustomerMaintenance {
  line: string;
  /** 有数BI / 数据中台 */
  label: string;
  /** 在保 / 半过期 / 过期 / 流失 / 交付 */
  status: string | null;
  /** 如 1在保+2过期 */
  structure: string | null;
  next_expire: string | null;
  expire: string | null;
  /** 来自哪里：任务表 / 维保总览 */
  source?: string | null;
}

export interface CustomerProfile {
  name: string;
  /** 签约公司，可能有多家（含集成商、代理商） */
  companies: string[];
  level: string | null;
  industry: string | null;
  sales: string | null;
  purchased: string[];
  business_status: string | null;
  maintenance: CustomerMaintenance[];
  environments: CustomerEnv[];
  cluster_type: string | null;
  synced_at: string;
}

export interface CustomerNote {
  id: string;
  /** note 团队补充 / error 资料有误 */
  kind: "note" | "error";
  content: string;
  author: string;
  author_id: string | null;
  created_at: string;
  updated_at: string;
}

export interface ServiceRecord {
  id: number;
  served_on: string;
  category: string | null;
  description: string | null;
  solution: string | null;
  /** 0 待跟进 / 1 已解决 / 2 部分解决 / null 未评定 */
  resolved: number | null;
  staff_name: string | null;
}

export interface CustomerCard {
  group_name: string | null;
  link: {
    customer: string | null;
    /** bind 售后系统群绑定 / tasks 任务表群对照 / manual 人工选；单聊：corp 公司名 / groups 他所在的客户群 / remark 备注 */
    source: string | null;
    candidates: string[];
    updated_by: string | null;
  };
  profile: CustomerProfile | null;
  /** 只给内部看的提醒，如这个群对应产品线的维保已过期 */
  alerts: string[];
  notes: CustomerNote[];
  records: ServiceRecord[];
  record_total: number;
  sync: { configured: boolean; synced_at: string | null; error: string | null; maintenance_updated_on: string | null };
  /** 企业微信单聊的对方（群为空） */
  contact?: SingleChat | null;
}

const groupQs = (channel: Channel, groupId: string, extra: Record<string, string> = {}) =>
  new URLSearchParams({ channel, group_id: groupId, ...extra }).toString();

export const fetchCustomerCard = (channel: Channel, groupId: string) =>
  afterChat(channel, groupId).then(() => call<CustomerCard>(`/api/customers/card?${groupQs(channel, groupId)}`));
export const fetchServiceRecords = (channel: Channel, groupId: string, offset: number, limit = 50) =>
  call<ServiceRecord[]>(`/api/customers/records?${groupQs(channel, groupId, { offset: String(offset), limit: String(limit) })}`);
export const searchCustomers = (q: string) =>
  call<{ name: string; companies: string[] }[]>(`/api/customers/search?${new URLSearchParams({ q })}`);
export const setCustomerLink = (channel: Channel, group_id: string, customer: string | null) =>
  put<CustomerCard["link"]>("/api/customers/link", { channel, group_id, customer });
export const addCustomerNote = (channel: Channel, group_id: string, kind: "note" | "error", content: string) =>
  post<CustomerNote>("/api/customers/notes", { channel, group_id, kind, content });
export const editCustomerNote = (id: string, content: string) =>
  call<CustomerNote>(`/api/customers/notes/${id}`, { method: "PATCH", body: JSON.stringify({ content }) });
export const deleteCustomerNote = (id: string) => call<void>(`/api/customers/notes/${id}`, { method: "DELETE" });
export const syncCustomers = () => post<{ status: string }>("/api/customers/sync");

// ---------- 模型用量（token） ----------

export interface UsageTotals {
  calls: number;
  failed: number;
  estimated: number;
  input_tokens: number;
  output_tokens: number;
  cached_tokens: number;
  total_tokens: number;
  cost: number | null;
  unpriced_tokens: number;
}

export interface ModelPrice {
  model: string;
  input_price: number;
  output_price: number;
  cached_price: number | null;
  updated_by?: string | null;
  updated_at?: string | null;
}

export interface UsageSummary {
  day: string;
  today: string;
  online: UsageTotals;
  eval: UsageTotals;
  purposes: { key: string; label: string; online: UsageTotals; eval: UsageTotals }[];
  models: { model: string; priced: boolean; totals: UsageTotals }[];
  groups: { group_name: string; totals: UsageTotals }[];
  days: { date: string; online: UsageTotals; eval: UsageTotals }[];
  prices: ModelPrice[];
  tracking_since: string | null;
}

export const fetchUsage = (day?: string, days = 7) =>
  call<UsageSummary>(`/api/usage?days=${days}${day ? `&day=${day}` : ""}`);
export const savePrice = (model: string, p: { input_price: number; output_price: number; cached_price: number | null }) =>
  call<ModelPrice>(`/api/usage/prices/${encodeURIComponent(model)}`, { method: "PUT", body: JSON.stringify(p) });
export const clearPrice = (model: string) =>
  call<void>(`/api/usage/prices/${encodeURIComponent(model)}`, { method: "DELETE" });

// ---- 运营看板（只有管理员能看）：智能客服数据由后台每 10 分钟从源表只读同步 ----
// 快照有 6.7MB：解析好的留在页面里，切回看板先直接显示；再带上次的版本号问一次，没变（204）就不再下载、解析。
// 版本号读 X-Snapshot-Version：公司网关会把 ETag 去掉（12-08 实测），浏览器自己的 304 用不上
let opsSnapshot: { version: string; data: Snapshot } | null = null;
export const cachedOpsSnapshot = (): Snapshot | null => opsSnapshot?.data ?? null;
export async function fetchOpsSnapshot(): Promise<Snapshot> {
  const known = opsSnapshot;
  const query = known ? `?${new URLSearchParams({ version: known.version })}` : "";
  const res = await fetch(`/api/ops/support/snapshot${query}`, { cache: "no-store" });
  if (res.status === 204 && known) return known.data;
  if (!res.ok) throw await failure(res);
  const version = res.headers.get("x-snapshot-version");
  const data = (await res.json()) as Snapshot;
  opsSnapshot = version ? { version, data } : null;
  return data;
}
export const fetchOpsAnswers = (date: string) => call<Record<string, { text: string; truncated: boolean }>>(`/api/ops/support/answers/${date}`);
export const fetchOpsSync = () => call<SyncStatus>("/api/ops/support/sync");
export const startOpsSync = () => post<SyncStatus>("/api/ops/support/sync");
export const fetchOpsAssignments = () => call<AssignmentSnapshot>("/api/ops/support/assignments");

// ---------- 团队设置 · 告警（通道监控） ----------

/** ok 正常 / bad 出问题 / idle 暂时看不出来（比如最近没有调用） / off 没启用 */
export type MonitorStatus = "ok" | "bad" | "idle" | "off";

export interface MonitorItem {
  key: string;
  group: string;
  name: string;
  status: MonitorStatus;
  detail: string | null;
  since: string | null;
  checked_at: string | null;
  /** 这次出问题最近一次发出泡泡的时间，没通知过为空 */
  notified_at: string | null;
  notify_count: number;
  muted: boolean;
}

export interface MonitorEvent {
  id: number;
  created_at: string;
  kind: "problem" | "repeat" | "recovery" | "test";
  title: string;
  body: string;
  receivers: string[];
  ok: boolean;
  error: string | null;
}

export interface MonitorOverview {
  items: MonitorItem[];
  checked_at: string | null;
  check_error: string | null;
  interval_seconds: number;
  enabled: boolean;
  receivers: string[];
  people: { name: string; email: string }[];
  after_minutes: number;
  repeat_minutes: number;
  repeat_max_minutes: number;
  popo_ready: boolean;
  link: string;
  drill: { started: string; until: string; by: string } | null;
  events: MonitorEvent[];
}

export const fetchMonitor = () => call<MonitorOverview>("/api/monitor");
export const saveMonitorSettings = (body: { receivers?: string[]; after_minutes?: number; repeat_minutes?: number }) =>
  call<MonitorOverview>("/api/monitor/settings", { method: "PUT", body: JSON.stringify(body) });
export const muteMonitorItem = (key: string, muted: boolean) =>
  call<MonitorOverview>(`/api/monitor/items/${encodeURIComponent(key)}/mute`, { method: "PUT", body: JSON.stringify({ muted }) });
export const sendMonitorTest = () => post<MonitorOverview>("/api/monitor/test");
export const startMonitorDrill = (minutes: number) => post<MonitorOverview>("/api/monitor/drill", { minutes });
export const stopMonitorDrill = () => call<MonitorOverview>("/api/monitor/drill", { method: "DELETE" });
export const checkMonitorNow = () => post<MonitorOverview>("/api/monitor/check");
