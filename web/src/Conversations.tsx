import { Fragment, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { usePageVisible } from "./visible";
import { keepForReload, restoredAfterReload } from "./newVersion";
import {
  handledBy,
  CHANNEL_LABEL,
  MISSED_LABEL,
  SEND_HELP,
  SENDER_OF,
  addColleague,
  assignConversation,
  takeOverConversation,
  inviteToConversation,
  assistConversation,
  markSideDone,
  SIDE_LABEL,
  cancelTask,
  dismissTask,
  endConversation,
  fetchConversation,
  fetchCustomerCard,
  fetchGroups,
  setGroupStar,
  readTransfer,
  fetchUpdates,
  fetchStaff,
  markNotColleague,
  editSentTask,
  isMaskedName,
  needsRealName,
  recallTask,
  setSenderAlias,
  reopen,
  resendTask,
  ConfirmAgentError,
  reasonOf,
  setGroupName,
  type Attachment,
  type Channel,
  type MentionRef,
  type Conversation,
  type ConversationEnd,
  type ConversationStart,
  type ConversationTakeover,
  type ConversationJoin,
  type DutyPair,
  type Handler,
  type Side,
  type CustomerCard as CustomerCardData,
  type Group,
  type GroupView,
  type InboxItem,
  type Message,
  type Reaction,
  type QuoteBrief,
  type SendTask,
  type SingleChat,
  type Staff,
  type StaffBrief,
  type TeamBrief,
  type Suggestion,
} from "./api";
import Composer from "./Composer";
import CustomerCard from "./CustomerCard";
import { ImageGallery, useImageViewer } from "./ImageViewer";
import MessageBody, { AttachmentView, QuoteRef, isImage } from "./MessageBody";
import { emojiGlyph } from "./emoji";
import { briefOf, findQuoted, findQuotedMedia, parseQuote, quotedMediaKind, type ParsedQuote } from "./quoteText";
import { ArrowDown, MessageSquarePlus, MessageSquareQuote, Star } from "lucide-react";
import { Avatar, SenderLine, isColleague, otherAccount, senderName } from "./Sender";
import ReflowTip from "./ReflowTip";
import StartPicker from "./StartPicker";
import { matchStaff } from "./staffMatch";
import { DutyTag, SideChip, doneText, handlerName, handlersTip, missingTeams, mySideOf, waitingOnMe } from "./Duty";
import { MentionText } from "./Mentions";
import { fetchGroupTickets, type TicketBrief } from "./tickets/api";
import TicketDialog, { TicketLine, type TicketDone } from "./tickets/TicketDialog";
import type { TicketSource } from "./tickets/api";
import Modal from "./portal/duty/Modal";
import { useVisibleInterval } from "./visible";
import { allDrafts } from "./draft";
import type { EnvironmentLink } from "./portal/customers/environmentLink";
import ChatSearch from "./ChatSearch";
import { chatLoading } from "./chatFirst";
import UpgradeDialog, { upgradeCount } from "./upgrades/UpgradeDialog";
import UpgradeDetail, { StageChip } from "./upgrades/UpgradeDetail";
import { fetchUpgrade, fetchUpgradeAccess, isOpen, listUpgrades, planWindow, refreshUpgrade, type Upgrade, type UpgradeAccess } from "./upgrades/api";

export interface ChatTarget {
  channel: Channel;
  group_id: string;
}

interface Props {
  me: Staff;
  sendCheck: { checking: boolean; unknown: boolean; refresh: () => void };
  canAutoSend: (channel: Channel) => boolean;
  notify: (text: string) => void;
  /** 打开知识库页（候选知识） */
  onOpenKnowledge: () => void;
  onEnvironment?: (link: EnvironmentLink) => void;
  /** 候选知识有变化（刷新知识库角标） */
  onKnowledgeChanged: () => void;
  /** 从工单页跳回聊天：打开这个群，reply 放进输入框；key 变了就跳 */
  jump?: { channel: Channel; group_id: string; reply?: string; key: number } | null;
  /** 打开工单页的某张工单 */
  onOpenTicket?: (id: string) => void;
  /** 建了工单（刷新导航红点） */
  onTicketsChanged?: () => void;
  /** 会话页是不是当前页（切到别的页时会话页还留着，但不再定时刷新） */
  active?: boolean;
}

/** 正在建工单：从哪进来的、带哪一轮 */
interface TicketAsk {
  source: TicketSource;
  target: ChatTarget;
  groupName: string | null;
  suggestionId: string | null;
  messageIds: string[];
}

// 「全部」：管理员看到所有的群；技术支持看到的是自己负责的、正在处理的群，叫「我的群」免得误会
const VIEWS: { key: GroupView; label: string; mine?: string; admin?: boolean }[] = [
  { key: "todo", label: "待处理" },
  { key: "unassigned", label: "待分配", admin: true },
  { key: "all", label: "全部", mine: "我的群" },
  { key: "starred", label: "特别关注" },
];

/** 这个群当前由谁负责、谁在处理 */
interface Who {
  owner: StaffBrief | null;
  /** 正在处理的人：群里每个组（按群里有哪几组的发送号）各一人，BI 组又分技术支持和运维 */
  handlers: Handler[];
  /** 这个群该各有一人处理的组（没人的可以拉进来） */
  teams: TeamBrief[];
  /** 这个群分不分技术支持和运维（两边是哪两个组） */
  pair: DutyPair | null;
  open: boolean;
  /** 进行中的会话是谁主动发起的 */
  startedBy: string | null;
}
const NOBODY: Who = {
  owner: null,
  handlers: [],
  teams: [],
  pair: null,
  open: false,
  startedBy: null,
};
const whoOf = (c: {
  owner: StaffBrief | null;
  handlers?: Handler[] | null;
  handler_teams?: TeamBrief[] | null;
  duty_pair?: DutyPair | null;
  conversation_open: boolean;
  started_by?: string | null;
}): Who => ({
  owner: c.owner,
  handlers: c.conversation_open ? (c.handlers ?? []) : [],
  teams: c.handler_teams ?? [],
  pair: c.duty_pair ?? null,
  open: c.conversation_open,
  startedBy: c.conversation_open ? (c.started_by ?? null) : null,
});
const OPEN: Suggestion["status"][] = ["generating", "ready", "failed"];

// 客户档案展开还是收起，记在各人自己的浏览器里；没记过时，宽屏默认展开
const CARD_KEY = "customerCard";
function loadCardOpen(): boolean {
  try {
    const v = localStorage.getItem(CARD_KEY);
    if (v) return v === "open";
  } catch {
    /* 浏览器禁用存储时忽略 */
  }
  return window.innerWidth >= 1440;
}
function saveCardOpen(open: boolean) {
  try {
    localStorage.setItem(CARD_KEY, open ? "open" : "closed");
  } catch {
    /* 同上 */
  }
}

const sameGroup = (a: ChatTarget | null, b: ChatTarget) => !!a && a.channel === b.channel && a.group_id === b.group_id;

/** 查不到群名的群（如外部客户群没有查询权限）显示成「未命名的群」，带上群 ID 末几位方便区分 */
const groupLabel = (name: string | null, id: string) => name ?? `未命名的群 · ${id.slice(-4)}`;
/** 单聊标签上的说明：对方是谁、哪家公司、只能用哪个号回 */
const singleTip = (c: SingleChat) =>
  c.contact_type === "popo"
    ? `同事「${c.contact_name}」在泡泡里私聊「${c.account_name}」，回复也由它发出`
    : `客户${c.contact_type === "wecom" ? "（企业微信用户）" : "（微信用户）"}「${c.contact_name}」${c.corp_name ? `，${c.corp_name}，` : ""}` +
      `和「${c.account_name}」的单聊，回复由这个号发出`;

function day(iso: string) {
  return new Date(iso).toLocaleDateString("zh-CN", { year: "numeric", month: "long", day: "numeric", weekday: "short" });
}

const hm = (iso: string) => new Date(iso).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
const ms = (iso: string) => new Date(iso).getTime();
const groupKey = (g: ChatTarget) => `${g.channel}:${g.group_id}`;

/** 查找后跳到的那条：滚到中间，闪一下底色 */
function flashRow(row: HTMLElement) {
  row.scrollIntoView({ block: "center" });
  row.classList.remove("flash");
  void row.offsetWidth; // 连着点同一条也重新闪
  row.classList.add("flash");
  window.setTimeout(() => row.classList.remove("flash"), 2400);
}

function shortTime(iso: string) {
  const d = new Date(iso);
  return new Date().toDateString() === d.toDateString()
    ? hm(iso)
    : d.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" });
}

const CANDIDATE_TAG: Partial<Record<string, string>> = { pending: "等同事看一眼", approved: "已沉淀为知识" };
const candidateTag = (c: NonNullable<Suggestion["candidate"]>) =>
  c.status === "proposed" && c.auto_state === "observing" ? "将自动沉淀为知识" : CANDIDATE_TAG[c.status];

/** 并入的建议可能又并进了更后面的一条：顺着找到最终那条（找不到就是没加载到） */
function mergedTarget(s: Suggestion, byId: Map<string, Suggestion>): Suggestion | null {
  let t = s.merged_into ? byId.get(s.merged_into) ?? null : null;
  for (let i = 0; t && t.status === "merged" && t.merged_into && i < 10; i++) t = byId.get(t.merged_into) ?? null;
  return t && t.status !== "merged" ? t : null;
}

function MergedChip({ target, focused, onFocus }: { target: Suggestion | null; focused: boolean; onFocus: () => void }) {
  const t = target;
  if (t && (t.status === "adopted" || t.status === "edited"))
    return (
      <span className="chip-status ok" title={t.final_content ?? undefined}>
        已一并回复{t.handled_by ? ` · ${t.handled_by}` : ""}
      </span>
    );
  if (t && t.status === "dismissed") return <span className="chip-status">已一并标为无需回复</span>;
  if (t && t.status === "answered") return <AnsweredChip s={t} />;
  if (t && t.status === "closed") return <span className="chip-status">会话已结束</span>;
  const tip = "客户接着又说了话，AI 把这几条合在一起写了一条建议";
  if (!t) return <span className="chip-status merged" title={tip}>已并入后面的建议</span>;
  return (
    <button className={`chip-status merged ${focused ? "on" : ""}`} title={tip} onClick={onFocus}>
      已并入下面的建议
    </button>
  );
}

/** 待回复收敛：AI 看这一轮和后面最新一条是同一件事（客户接着说、内部讨论、已过时），并了过去；其实要单独回就点「要回复」 */
function FoldedChip({ s, focused, onFocus, onReopen }: { s: Suggestion; focused: boolean; onFocus: () => void; onReopen: () => void }) {
  return (
    <span className="chip-fold">
      <button
        className={`chip-status merged ${focused ? "on" : ""}`}
        title={`AI 看了上下文：${(s.fold_note ?? "").replace(/[。.\s]+$/, "")}。回最新那条时一起回，待回复里不再单独算一项`}
        onClick={onFocus}
      >
        已并到最新一条待回复
      </button>
      <button className="link" title="这条其实要单独回：改回待回复" onClick={onReopen}>
        要回复
      </button>
    </span>
  );
}

/** 之后我方在群里回了话，这条一并算已回复；回的没答到这条，点「要回复」改回待回复 */
function AnsweredChip({ s, onReopen }: { s: Suggestion; onReopen?: () => void }) {
  return (
    <span
      className="chip-status ok"
      title={`${s.handled_by ? `${s.handled_by} ` : "我方"}在后面回了话，之前没回的这几条一起算已回复${onReopen ? "。回的没答到这条，点「要回复」改回待回复" : ""}`}
    >
      已一并回复{s.handled_by ? ` · ${s.handled_by}` : ""}
      {onReopen && (
        <button className="link" onClick={onReopen}>
          要回复
        </button>
      )}
    </span>
  );
}

function TicketChip({ s, onOpen }: { s: Suggestion; onOpen?: (id: string) => void }) {
  if (!s.ticket) return null;
  return (
    <button className="chip-status tk" title="这一轮转成了工单，点开看进度" onClick={() => onOpen?.(s.ticket!.id)}>
      已转工单 {s.ticket.number}
    </button>
  );
}

function SugChip({ s, focused, recalled, onFocus, onReopen, onOpenTicket }: { s: Suggestion; focused: boolean; recalled?: boolean; onFocus: () => void; onReopen: () => void; onOpenTicket?: (id: string) => void }) {
  if (s.awaiting_answer)
    return (
      <span className="chip-line">
        <button
          className={`chip-status open ack ${focused ? "on" : ""}`}
          title={`${s.acked_by ?? "我方"}已先回「${s.ack_content ?? ""}」。点一下在下方看 AI 建议，正式答复发出后记在这一轮`}
          onClick={onFocus}
        >
          已接住 · 待正式答复
        </button>
        <TicketChip s={s} onOpen={onOpenTicket} />
      </span>
    );
  if (s.ticket && !["adopted", "edited"].includes(s.status))
    return (
      <span className="chip-line">
        {["generating", "ready", "failed"].includes(s.status) ? (
          <button className={`chip-status open ${s.status} ${focused ? "on" : ""}`} onClick={onFocus}>
            {{ generating: "AI 生成中…", ready: "AI 建议待处理", failed: "AI 建议生成失败" }[s.status as "generating" | "ready" | "failed"]}
          </button>
        ) : (
          s.status === "answered" ? (
            <AnsweredChip s={s} />
          ) : (
            <span className="chip-status">{s.status === "closed" ? "会话已结束" : "无需回复"}</span>
          )
        )}
        <TicketChip s={s} onOpen={onOpenTicket} />
      </span>
    );
  if (s.status === "adopted" || s.status === "edited") {
    const tag = s.candidate && candidateTag(s.candidate);
    return (
      <span className="chip-line">
        <span className="chip-status ok" title={s.final_content ?? undefined}>已回复{s.handled_by ? ` · ${s.handled_by}` : ""}</span>
        {s.missed && (
          <span className="chip-status miss" title={`${MISSED_LABEL[s.missed]}，已进知识库的「待补知识」`}>
            AI 没答上
          </span>
        )}
        {tag && <span className="chip-status kn" title={s.candidate!.question}>{tag}</span>}
        <TicketChip s={s} onOpen={onOpenTicket} />
      </span>
    );
  }
  if (s.status === "dismissed" && s.auto_dismissed)
    return (
      <span className="chip-status auto" title={s.reason ?? undefined}>
        {recalled ? "客户已撤回，无需回复" : "AI 判断无需回复"}
        <button className="link" onClick={onReopen}>要回复</button>
      </span>
    );
  if (s.status === "dismissed") return <span className="chip-status">无需回复</span>;
  if (s.status === "answered") return <AnsweredChip s={s} onReopen={onReopen} />;
  if (s.status === "closed")
    return (
      <span className="chip-status" title={`${s.handled_by ?? ""}结束会话时这条还没回复`}>
        会话已结束
      </span>
    );
  const label = { generating: "AI 生成中…", ready: "AI 建议待处理", failed: "AI 建议生成失败" }[
    s.status as "generating" | "ready" | "failed"
  ];
  return (
    <button className={`chip-status open ${s.status} ${focused ? "on" : ""}`} onClick={onFocus}>
      {label}
    </button>
  );
}

/** 结束时间：今天的只写几点几分，别的天带上日期 */
function endTime(iso: string) {
  return new Date().toDateString() === new Date(iso).toDateString()
    ? hm(iso)
    : `${new Date(iso).toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" })} ${hm(iso)}`;
}

/** 我这一份原本是谁的（泡泡 #77）：按我负责的那个组在这个群的负责人，不是整个群的负责人。
 * 广州公交中台组那份负责人华柄印不在转给魏璐璐，原来写「替张鸿运」（整个群的负责人、中台运维的），以为分错了。
 * BI 运维那边和原来一样不写「替谁」。 */
function insteadOf(h: Handler, me: Staff): StaffBrief | null {
  const o = h.slot_owner;
  return o && o.id !== me.id && h.side !== "ops" ? o : null;
}

function WhoChip({ who, me, lastEnd }: { who: Who; me: Staff; lastEnd?: ConversationEnd }) {
  const { owner, handlers } = who;
  const ownerText = owner ? `负责人 ${owner.id === me.id ? "是我" : owner.name}` : "这个群还没有负责人";
  if (who.open && !handlers.length) return <span className="owner-chip warn" title={ownerText}>待分配</span>;
  if (who.open && handlers.length > 1) {
    const sided = !!who.pair && handlers.some((h) => h.side === "ops");
    const tip = `${handlersTip(handlers, me.id)}\n每组一人，各自用本组的号回复，点结束只结束自己那一份${sided ? "；BI 的技术支持和运维共用一个号，技术支持负责收口" : ""}\n${ownerText}`;
    const others = handlers.filter((h) => h.id !== me.id);
    const mine = handlers.find((h) => h.id === me.id);
    const instead = mine && insteadOf(mine, me);
    const text = others.length < handlers.length
      ? `我和${others.length > 2 ? `${handlerName(others[0])}等${others.length}人` : others.map(handlerName).join("、")}一起处理`
      : `${handlers.length > 3 ? `${handlerName(handlers[0])}等${handlers.length}人` : handlers.map(handlerName).join("、")} 处理中`;
    return <span className="owner-chip" title={instead ? `${tip}\n我这一份替 ${instead.name} 处理（${mine?.team_name ?? "本组"}在这个群的负责人）` : tip}>{text}</span>;
  }
  if (who.open) {
    const h = handlers[0];
    const instead = h.id === me.id ? insteadOf(h, me) : null;
    const text =
      h.id === me.id
        ? who.startedBy === me.name
          ? "我发起的会话"
          : instead
            ? `替${instead.name}处理`
            : "我在处理"
        : `${handlerName(h)} 处理中`;
    const slotText = instead && instead.id !== owner?.id ? `；${h.team_name ?? "本组"}这一份的负责人是 ${instead.name}` : "";
    return <span className="owner-chip" title={h.team_name ? `${ownerText}${slotText}。${h.name} · ${h.team_name}` : ownerText}>{text}</span>;
  }
  if (lastEnd)
    return (
      <span className="owner-chip" title={ownerText}>
        已结束 · {lastEnd.ended_by ? `${lastEnd.ended_by} ` : ""}{endTime(lastEnd.ended_at)}
      </span>
    );
  return <span className="owner-chip">{owner ? ownerText : "没有负责人"}</span>;
}

/** 聊天记录里的分隔线：会话结束、主动发起会话、「我来接」、拉人一起处理 */
type Mark = {
  id: string;
  at: string;
  end?: ConversationEnd;
  start?: ConversationStart;
  take?: ConversationTakeover;
  join?: ConversationJoin;
};

/** 技术支持和运维分工：谁被拉进来、AI 转给了谁；同事点「转给」转给了谁 */
function joinText(j: ConversationJoin): string {
  const side = j.side === "team" ? (j.team_name ?? "另一组") : SIDE_LABEL[j.side];
  if (j.kind === "ai_switch" && j.side === "support" && j.reason) return `AI 判断${j.reason}，转给 ${j.staff_name}${j.from_name ? `（原来 ${j.from_name}）` : ""}`;
  if (j.kind === "ai_switch") return `AI 判断是${side}的问题，转给 ${j.staff_name}${j.from_name ? `（原来 ${j.from_name}）` : ""}`;
  if (j.kind === "ai_add") return `AI 判断这一轮也要${side}处理，拉 ${j.staff_name} 一起处理`;
  if (j.kind === "away_switch") return `${j.from_name ?? "原来处理的人"} 不在线，客户的新消息转给 ${j.staff_name}`;
  if (j.kind === "assist") return `${j.by_name ?? "同事"} 请 ${j.staff_name} 协助`;
  // 泡泡 #80：结束自己那一份原来不留记录，从待处理里消失了查不到是谁点的
  if (j.kind === "leave")
    return j.reason === "assist"
      ? `${j.staff_name} 结束了协助`
      : `${j.staff_name} 结束了${j.team_name ? `${j.team_name}这一份` : "自己这一份"}，其他同事接着处理`;
  if (j.kind === "transfer") {
    if (j.by_name === j.staff_name) return `${j.staff_name} 把会话接了过来${j.from_name ? `（原来 ${j.from_name}）` : ""}`;
    const from = j.from_name && j.from_name !== j.by_name ? `${j.from_name} 手上的` : "";
    return `${j.by_name ?? "同事"} 把${from}会话转给 ${j.staff_name}`;
  }
  if (j.by_name && j.by_name === j.staff_name) return `${j.staff_name} 加入一起处理（${side}）`;
  return `${j.by_name ?? "同事"} 拉 ${j.staff_name} 一起处理（${side}）`;
}

function MarkSep({ mark }: { mark: Mark }) {
  if (mark.end) return <EndSep end={mark.end} />;
  if (mark.join)
    return (
      <div className="end-sep start join" title={mark.join.reason ? `AI 的理由：${mark.join.reason}` : undefined}>
        <span>
          {joinText(mark.join)} · {endTime(mark.at)}
        </span>
      </div>
    );
  if (mark.take)
    return (
      <div className="end-sep start">
        <span>
          {mark.take.by_name} 接过了会话{mark.take.from_name ? `（原来 ${mark.take.from_name} 在处理）` : ""} · {endTime(mark.at)}
        </span>
      </div>
    );
  return (
    <div className="end-sep start">
      <span>{mark.start!.started_by} 发起了会话 · {endTime(mark.at)}</span>
    </div>
  );
}

function EndSep({ end }: { end: ConversationEnd }) {
  const when = endTime(end.ended_at);
  return (
    <div className="end-sep" title={end.closed_count ? `${end.closed_count} 条没回复的消息随会话结束` : undefined}>
      <span>
        {end.ended_by ? `${end.ended_by} 结束了会话` : "会话已结束"} · {when}
      </span>
    </div>
  );
}

type TaskAction = "resend" | "cancel" | "dismiss" | "recall";

/** 还剩多久，如「1:32」「3 小时」 */
function left(ms: number): string {
  const s = Math.max(0, Math.ceil(ms / 1000));
  if (s >= 3600) return `${Math.floor(s / 3600)} 小时`;
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

/** 后台有变化时群列表最多隔这么久重拉一次 */
const GROUPS_GAP_MS = 4_000;
/** 后台没变化时群列表也隔这么久重拉一次（负责人、群名这类不算进变化版本号的） */
const GROUPS_IDLE_MS = 30_000;
/** 当前群没变化时聊天记录也隔这么久刷新一次（兜底：「刚发出」过了时间收起这类不算进变化版本号的）。
 * 一次刷新要把最近一百条连 AI 建议整段重拉（平均 250KB，后台 0.1–0.3 秒），12-18 抓包刷新里大半是这个兜底 */
const REFRESH_IDLE_MS = 60_000;
/** 有消息正在发送时多久问一次当前群有没有变化：发出、失败、撤回都会变，变了马上重拉，发完一两秒内显示结果 */
const SENDING_CHECK_MS = 1_000;
/** 正在发送时没看到变化也隔这么久整段刷新一次（兜底：换了发送电脑这类提示不算进变化版本号）。
 * 以前发送时每秒整段重拉聊天记录，一个人连发几条，后台就被它占住，所有人切群跟着慢（12-18） */
const SENDING_REFRESH_MS = 5_000;

/** 最近打开过的群上次显示的聊天记录：切回来先显示它，同时去取最新的，不用对着「加载中」干等（12-16 后台忙时切群要等十几秒） */
interface Snapshot {
  items: InboxItem[];
  outbox: SendTask[];
  ends: ConversationEnd[];
  starts: ConversationStart[];
  takes: ConversationTakeover[];
  joins: ConversationJoin[];
  who: Who;
  single: SingleChat | null;
  moreBefore: boolean;
  moreAfter: boolean;
}
const SNAPSHOT_MAX = 30;
const REMIND_NAMES = 3; // 「还在等回复」的提醒里最多直接列几个群名
const snapshots = new Map<string, Snapshot>(); // 换页面再回来也还在；按登录的人分开存
const snapshotKey = (me: string, t: ChatTarget) => `${me}|${t.channel}|${t.group_id}`;
const toSnapshot = (c: Conversation): Snapshot => ({
  items: c.items, outbox: c.outbox, ends: c.ends, starts: c.starts ?? [], takes: c.takeovers ?? [], joins: c.joins ?? [],
  who: whoOf(c), single: c.single ?? null, moreBefore: c.has_more_before, moreAfter: c.has_more_after,
});

/** 鼠标停在群上、按下去时就先去取聊天记录，点开时多半已经到了（12-17 切新群还要 0.3–0.9 秒）。
 * 刚取的（还在路上或不到这么久）点开时直接用，不再取一次；再早的只当「上次看过的」先显示，点开照常取最新的 */
const PREFETCH_FRESH_MS = 1_500;
const PREFETCH_HOVER_MS = 120; // 停这么久才算要点，鼠标划过不取
function readLatest(t: ChatTarget) {
  const request = new AbortController();
  const timer = window.setTimeout(() => request.abort(), 8000);
  const p = fetchConversation(t.channel, t.group_id, { signal: request.signal })
    .finally(() => window.clearTimeout(timer));
  return { at: Date.now(), p, request };
}

function canRetryRead(error: unknown) {
  const status = (error as { status?: number })?.status;
  return !status || status >= 500;
}

function refreshGate() {
  return { blocked: undefined as string | undefined, opened: false,
    request: null as AbortController | null, again: false, toBottom: false,
    retry: undefined as number | undefined, failures: 0, version: undefined as string | undefined };
}

const prefetched = new Map<string, ReturnType<typeof readLatest>>();
function prefetchConversation(me: string, t: ChatTarget) {
  const key = snapshotKey(me, t);
  const hit = prefetched.get(key);
  if (snapshots.has(key) || (hit && Date.now() - hit.at < PREFETCH_FRESH_MS)) return; // 看过的群点开就能先显示
  hit?.request.abort();
  const read = readLatest(t);
  const { p } = read;
  prefetched.set(key, read);
  p.then(
    (c) => {
      if (!snapshots.has(key)) snapshots.set(key, toSnapshot(c));
      while (snapshots.size > SNAPSHOT_MAX) snapshots.delete(snapshots.keys().next().value as string);
    },
    () => prefetched.get(key)?.p === p && prefetched.delete(key),
  );
  while (prefetched.size > 20) prefetched.delete(prefetched.keys().next().value as string);
}
function takePrefetched(me: string, t: ChatTarget) {
  const key = snapshotKey(me, t);
  const hit = prefetched.get(key);
  prefetched.delete(key);
  if (hit && Date.now() - hit.at < PREFETCH_FRESH_MS) return hit;
  hit?.request.abort();
  return null;
}

/** 隔 every 毫秒刷新一次当前时间（0 = 不刷新） */
function useNow(every: number): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    if (!every) return;
    setNow(Date.now());
    const t = setInterval(() => setNow(Date.now()), every);
    return () => clearInterval(t);
  }, [every]);
  return now;
}

const recallTip = (channel: Channel) => `${CHANNEL_LABEL[channel]}的规定：只能撤回 24 小时内发出的消息`;

/** 撤回按钮能不能点、还剩多久。最后 10 分钟每秒走倒计时，之前半分钟看一次。 */
function useRecall(task: SendTask, canRecall: boolean) {
  const recall = task.recall_status ?? null;
  const recalling = recall === "queued" || recall === "recalling";
  const until = task.status === "sent" && task.recall_until ? new Date(task.recall_until).getTime() : null;
  const watch = !!until && canRecall && !recalling && recall !== "recalled";
  const [soon, setSoon] = useState(() => !!until && until - Date.now() < 10 * 60_000);
  const now = useNow(!watch || until! < Date.now() - 60_000 ? 0 : soon ? 1000 : 30_000);
  useEffect(() => {
    if (until && !soon && until - now < 10 * 60_000) setSoon(true);
  }, [until, now, soon]);
  const open = watch && now < until!;
  return {
    recall,
    recalling,
    open,
    over: watch && now >= until!,
    /** 最后 10 分钟显示倒计时 */
    countdown: open && until! - now < 10 * 60_000 ? left(until! - now) : null,
  };
}

/** 撤回的进度和结果 */
function RecallBadge({ task, hideRecalled }: { task: SendTask; hideRecalled?: boolean }) {
  const by = task.agent_label;
  if (task.status !== "sent" || !task.recall_status) return null;
  if (task.recall_status === "recalled" && hideRecalled) return null;
  return {
    queued: <span className="badge send">等{by ? ` ${by} ` : "发送电脑"}撤回…</span>,
    recalling: <span className="badge send">{by ? `${by} 正在撤回…` : "发送电脑正在撤回…"}</span>,
    recalled: <span className="badge warn">已撤回{task.recall_by ? `（${task.recall_by}）` : ""}</span>,
    partial: <span className="badge err">只撤回了一部分</span>,
    failed: <span className="badge err">没撤回</span>,
  }[task.recall_status];
}

/** 确认条一出现就滚到看得见的地方（消息在聊天栏最下面时，确认条常被挡在可视范围外） */
function reveal(el: HTMLElement | null) {
  if (el) requestAnimationFrame(() => el.scrollIntoView({ block: "nearest", behavior: "smooth" }));
}

// 仅生成企微撤回提示。按发送任务核对组成，不从相邻气泡猜测。
function recallCopy(channel: Channel, task: SendTask) {
  if (channel !== "wecom") return null;
  const text = !!task.content.trim();
  const ids = task.message_ids ?? [];
  const count = task.attachments.length + Number(text);
  if (!task.landed || !count || ids.length !== count || new Set(ids).size !== count ||
      ids.some(id => !id) || task.recall_status === "partial" || task.attachments.some(a => !a.mime)) {
    return { label: "撤回本次发送", question: "尝试撤回本次发送？",
      note: "会按整次发送处理，具体范围尚未核实，可能包含多条消息。请先核对企微聊天记录。" };
  }
  const images = task.attachments.filter(isImage).length;
  const files = task.attachments.length - images;
  const media = [images && `${images} 张图片`, files && `${files} 个文件`].filter(Boolean).join("、");
  const parts = [media, text && "文字"].filter(Boolean).join("和");
  const label = count === 1 ? "撤回" : images && text && !files ? "撤回本次图文" : "撤回本次发送";
  return { label, question: `撤回本次发送的${media ? " " : ""}${parts}？`,
    note: count === 1 ? "将在企微中尝试撤回这条消息。" : "将逐条尝试撤回，不能单独选择其中一条。请核对每条撤回结果。" };
}

/** 撤回前的确认 */
function RecallConfirm({
  task,
  channel,
  busy,
  open,
  countdown,
  onConfirm,
  onCancel,
}: {
  task: SendTask;
  channel: Channel;
  busy: boolean;
  open: boolean;
  countdown: string | null;
  onConfirm: () => Promise<void>;
  onCancel: () => void;
}) {
  const copy = recallCopy(channel, task);
  return (
    <div className="confirm-send" ref={reveal}>
      <span>
        {copy?.question ?? "撤回这条消息？"}
        <small className="confirm-note">
          {copy?.note ?? `${SENDER_OF[channel]}会在${CHANNEL_LABEL[channel]}群里把它撤回，群里会显示「撤回了一条消息」。`}
          {countdown && `还剩 ${countdown}，超过就撤不回了。`}
        </small>
      </span>
      <button className="primary" disabled={busy || !open} onClick={onConfirm}>
        确认撤回
      </button>
      <button disabled={busy} onClick={onCancel}>取消</button>
    </div>
  );
}

/** 管理员给渠道没给真名的人填真名：飞书只给了打码名，泡泡只有邮箱前缀 */
function NameFill({
  channel,
  masked,
  busy,
  onSave,
  onCancel,
}: {
  channel: Channel;
  masked: string;
  busy: boolean;
  onSave: (name: string) => void;
  onCancel: () => void;
}) {
  const [name, setName] = useState("");
  const ok = name.trim() !== "" && !isMaskedName(name);
  return (
    <div className="mate-ask name-fill" role="dialog" aria-label="填写真名">
      <p>
        {channel === "popo"
          ? `泡泡只给了这个人的邮箱，所以先显示成「${masked}」。在泡泡里点他的头像能看到名字，填上后他以前和以后的消息都显示这个名字。`
          : `飞书没给这个人的真名，只给了「${masked}」（对方企业不让应用看成员姓名）。在飞书里点他的头像能看到真名，填上后工作台里他说的话、别人 @ 他、引用他的话都显示真名，以前的消息也一起改好。`}
      </p>
      <input
        autoFocus
        value={name}
        maxLength={64}
        placeholder="真名"
        onChange={(e) => setName(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === "Enter" && ok && !busy) onSave(name.trim());
          if (e.key === "Escape") onCancel();
        }}
      />
      <div className="mate-actions">
        <button className="primary" disabled={busy || !ok} onClick={() => onSave(name.trim())}>
          保存
        </button>
        <button disabled={busy} onClick={onCancel}>取消</button>
      </div>
    </div>
  );
}

/** 发出后直接改过：谁、几点改的 */
function EditedTag({ channel, task }: { channel: Channel; task: SendTask }) {
  if (!task.edited_at) return null;
  return (
    <span className="badge" title={`在${CHANNEL_LABEL[channel]}里直接改了原消息，群里看到的是改后的内容`}>
      已修改（{task.edited_by ? `${task.edited_by} ` : ""}{hm(task.edited_at)}）
    </span>
  );
}

/** 直接改已发出的消息（钉钉、飞书的「重新编辑」）：改好保存，群里那条就地改掉，不撤回重发 */
function EditSent({
  channel,
  task,
  busy,
  onSave,
  onCancel,
}: {
  channel: Channel;
  task: SendTask;
  busy: boolean;
  onSave: (text: string) => Promise<boolean>;
  onCancel: () => void;
}) {
  const [text, setText] = useState(task.content);
  const changedText = text.trim() !== "" && text.trim() !== task.content.trim();
  return (
    <div className="confirm-send edit-sent" ref={reveal}>
      <textarea
        autoFocus
        value={text}
        rows={Math.min(8, Math.max(2, text.split("\n").length))}
        onChange={(e) => setText(e.target.value)}
      />
      <small className="confirm-note">
        保存后{CHANNEL_LABEL[channel]}群里的原消息会直接改成新内容，不撤回、不重发
        {channel === "feishu" ? "（飞书一条最多改 20 次）" : ""}。图片和文件改不了。
      </small>
      <div className="edit-sent-actions">
        <button className="primary" disabled={busy || !changedText} onClick={async () => (await onSave(text)) && onCancel()}>
          保存修改
        </button>
        <button disabled={busy} onClick={onCancel}>取消</button>
      </div>
    </div>
  );
}

/** 工作台发出、已在聊天记录里认出来的消息：显示在那条消息下面——谁发的、撤回 */
function SentFooter({
  channel,
  task,
  busy,
  canRecall,
  messageRecalled,
  onAction,
  onReedit,
  onEdit,
}: {
  channel: Channel;
  task: SendTask;
  busy: boolean;
  canRecall: boolean;
  /** 聊天记录里那条已经标了「已撤回」 */
  messageRecalled: boolean;
  onAction: (kind: TaskAction) => Promise<ConfirmAgentError | void>;
  onReedit: () => void;
  /** 直接改群里那条（钉钉、飞书），改成了返回 true */
  onEdit: (text: string) => Promise<boolean>;
}) {
  const [ask, setAsk] = useState(false);
  const [editing, setEditing] = useState(false);
  const r = useRecall(task, canRecall);
  return (
    <>
      <div className="outbox-status sent-footer">
        <span className="sent-by">由 {task.created_by ?? "工作台"} 在工作台发出</span>
        <EditedTag channel={channel} task={task} />
        <RecallBadge task={task} hideRecalled={messageRecalled} />
        {task.can_edit && canRecall && !messageRecalled && !editing && !ask && (
          <button className="link" disabled={busy} onClick={() => setEditing(true)}>修改</button>
        )}
        {r.open && !ask && (
          <button className="link" disabled={busy} onClick={() => setAsk(true)}>
            {recallCopy(channel, task)?.label ?? "撤回"}{r.countdown && <span className="recall-left">（还剩 {r.countdown}）</span>}
          </button>
        )}
        {r.over && <span className="recall-over" title={recallTip(channel)}>已过撤回时间</span>}
        {r.recall === "recalled" && canRecall && (task.content || task.attachments.length > 0) && (
          <button className="link" disabled={busy} onClick={onReedit}>重新编辑</button>
        )}
        {(r.recall === "failed" || r.recall === "partial") && task.recall_error && (
          <span className="send-error">{task.recall_error}</span>
        )}
        {task.warning && <span className="send-warn">{task.warning}</span>}
      </div>
      {editing && (
        <EditSent channel={channel} task={task} busy={busy} onSave={onEdit} onCancel={() => setEditing(false)} />
      )}
      {ask && (
        <RecallConfirm
          task={task}
          channel={channel}
          busy={busy}
          open={r.open}
          countdown={r.countdown}
          onConfirm={async () => {
            await onAction("recall");
            setAsk(false);
          }}
          onCancel={() => setAsk(false)}
        />
      )}
    </>
  );
}

function pendingFiles(channel: Channel | undefined, task: SendTask) {
  if (channel !== "wecom" || task.status !== "sent" || task.landed || task.recall_status === "recalled") return null;
  const files = task.attachments.flatMap((a, i) => a.mime.startsWith("image/") ? [] : [i]);
  if (!files.length) return null;
  const matched = new Set(task.archived_file_indexes ?? []);
  const count = files.filter((i) => matched.has(i)).length;
  return { matched, count, total: files.length };
}

function OutboxBubble({
  channel,
  task,
  busy,
  canRecall,
  mine,
  onAction,
  onReedit,
  onEdit,
}: {
  channel: Channel;
  task: SendTask;
  busy: boolean;
  /** 发这条的人和管理员能撤回 */
  canRecall: boolean;
  /** 我自己发的、或排给自己组用的号：放右边；别的组的号放左边 */
  mine: boolean;
  /** 重新发送时本组的号发不了，返回可以改用的别组的号，由同事确认 */
  onAction: (kind: TaskAction, agentId?: string) => Promise<ConfirmAgentError | void>;
  /** 撤回后把内容放回输入框，改了再发 */
  onReedit: () => void;
  /** 直接改群里那条（钉钉、飞书），改成了返回 true */
  onEdit: (text: string) => Promise<boolean>;
}) {
  const [recallAsk, setRecallAsk] = useState(false);
  const [editing, setEditing] = useState(false);
  const [alt, setAlt] = useState<ConfirmAgentError | null>(null);
  const by = task.agent_label;
  const r = useRecall(task, canRecall);
  const recall = r.recall;
  const files = pendingFiles(channel, task);
  const status = {
    queued: <span className="badge send">{by ? `排队等 ${by} 发送` : "排队等待发送"}</span>,
    sending: <span className="badge send">{by ? `${by} 正在发送…` : "发送电脑正在发送…"}</span>,
    sent: files ? (
      <span className="badge warn">文件存档已匹配 {files.count}/{files.total}</span>
    ) : <span className="badge ok">{by ? `已由 ${by} 发出` : "已发出"} · 稍后出现在聊天记录里</span>,
    failed: <span className="badge err">发送失败</span>,
    cancelled: <span className="badge warn">已取消</span>,
    manual: <span className="badge">已处理，不再发送</span>,
  }[task.status];
  const recallBadge = task.status === "sent" && recall ? <RecallBadge task={task} /> : null;
  const needsAction = task.status === "failed" || task.status === "cancelled";
  return (
    <div className={`bubble-row staff ${mine ? "mine" : "acct"} outbox ${task.status} ${recall === "recalled" ? "recalled" : ""}`}>
      <Avatar name={task.created_by} customer={false} />
      <div className="msg-col">
        <SenderLine name={task.created_by ?? "工作台"} kind="internal" at={task.created_at} />
        {task.attachments.map((a, i) => (
          <Fragment key={`${a.id}-${i}`}>
            <AttachmentView att={a} />
            {files && !a.mime.startsWith("image/") && (
              <span className={files.matched.has(i) ? "badge ok" : "badge warn"}>
                {files.matched.has(i) ? "已匹配企微存档" : "文件待核实"}
              </span>
            )}
          </Fragment>
        ))}
        {task.content && (
          <div className="bubble">
            <MentionText text={task.content} mentions={task.mentions} />
          </div>
        )}
        {task.quote && <QuoteRef who={task.quote.sender_name} text={task.quote.summary} />}
        <div className="outbox-status">
          {recallBadge ?? status}
          {files && !recall && (
            <span className="send-warn">
              {files.count < files.total ? "文件尚未全部确认，可能仍在上传或同步。" : "其余消息尚未确认。"}
              请先核对企微聊天记录，避免重复发送。
            </span>
          )}
          <EditedTag channel={channel} task={task} />
          {task.can_edit && canRecall && !editing && !recallAsk && (
            <button className="link" disabled={busy} onClick={() => setEditing(true)}>修改</button>
          )}
          {r.open && !recallAsk && (
            <button className="link" disabled={busy} onClick={() => setRecallAsk(true)}>
              {recallCopy(channel, task)?.label ?? "撤回"}{r.countdown && <span className="recall-left">（还剩 {r.countdown}）</span>}
            </button>
          )}
          {r.over && <span className="recall-over" title={recallTip(channel)}>已过撤回时间</span>}
          {recall === "recalled" && canRecall && (task.content || task.attachments.length > 0) && (
            <button className="link" disabled={busy} onClick={onReedit}>重新编辑</button>
          )}
          {(recall === "failed" || recall === "partial") && task.recall_error && (
            <span className="send-error">{task.recall_error}</span>
          )}
          {task.status === "failed" && task.error && <span className="send-error">{task.error}</span>}
          {task.status !== "failed" && task.warning && <span className="send-warn">{task.warning}</span>}
          {task.handoff && <span className="send-handoff">{task.handoff}</span>}
          {task.status === "queued" && (
            <button className="link" disabled={busy} onClick={() => onAction("cancel")}>取消发送</button>
          )}
          {needsAction && !alt && (
            <>
              <button
                className="link"
                disabled={busy}
                onClick={async () => {
                  // 直接重新发；本组的号发不了时才问要不要改用别组的号
                  const other = await onAction("resend");
                  if (other) setAlt(other);
                }}
              >
                {task.partially_sent ? "重发没发出的部分" : "重新发送"}
              </button>
              <button
                className="link"
                disabled={busy}
                title={task.status === "failed" ? `重新发送也发不出去时，${SEND_HELP}；有人帮忙发出后点这里标成已处理` : undefined}
                onClick={() => onAction("dismiss")}
              >
                {task.status === "failed" ? "已另外发出" : "不发了"}
              </button>
            </>
          )}
        </div>
        {editing && (
          <EditSent channel={channel} task={task} busy={busy} onSave={onEdit} onCancel={() => setEditing(false)} />
        )}
        {recallAsk && (
          <RecallConfirm
            task={task}
            channel={channel}
            busy={busy}
            open={r.open}
            countdown={r.countdown}
            onConfirm={async () => {
              await onAction("recall");
              setRecallAsk(false);
            }}
            onCancel={() => setRecallAsk(false)}
          />
        )}
        {alt && (
          <div className="confirm-send alt" ref={reveal}>
            <span>
              {reasonOf(alt.message)}要改用「<b>{alt.label}</b>」重新发送吗？
              <small className="confirm-warn">这个号不是你们组的，客户会看到由它回复。</small>
            </span>
            <button
              className="primary"
              disabled={busy}
              onClick={async () => {
                await onAction("resend", alt.agentId);
                setAlt(null);
              }}
            >
              改用它发送
            </button>
            <button disabled={busy} onClick={() => setAlt(null)}>取消</button>
          </div>
        )}
      </div>
    </div>
  );
}

export default function Conversations({ me, sendCheck, canAutoSend, notify, onOpenKnowledge, onEnvironment, onKnowledgeChanged, jump, onOpenTicket, onTicketsChanged, active = true }: Props) {
  const admin = me.role === "admin";
  // 人看得到会话页时才定时刷新：会话页是当前页、浏览器标签页显示着（12-07 后台标签页和别的页的刷新把后台挤满了）
  const visible = usePageVisible();
  const live = active && visible;
  // 上线新版自动刷新页面后，接着打开刷新前的群和列表
  const [restored] = useState(() => restoredAfterReload<{ view: GroupView; target: ChatTarget | null }>("conversations"));
  const [view, setView] = useState<GroupView>(restored?.view ?? "todo");
  const [groups, setGroups] = useState<Group[]>([]);
  const [moreGroups, setMoreGroups] = useState(false);
  const [loadingGroups, setLoadingGroups] = useState(false);
  const groupRequests = useRef(0);
  const groupPages = useRef(1);
  const [starBusy, setStarBusy] = useState<Set<string>>(new Set());
  const submitting = useRef(new Set<string>());
  const listOwner = useRef({ view, id: me.id });
  listOwner.current = { view, id: me.id };
  const [search, setSearch] = useState("");
  // 小列表仍即时本地搜索；只有超出首批的会话才需要跨页查询。
  const [overflowView, setOverflowView] = useState<GroupView | null>(null);
  const [query, setQuery] = useState("");
  const groupQuery = overflowView === view ? query : "";
  useEffect(() => {
    const text = search.trim().slice(0, 100);
    if (overflowView !== view || !text) { setQuery(""); return; }
    const timer = window.setTimeout(() => setQuery(text), 250);
    return () => window.clearTimeout(timer);
  }, [search, overflowView, view]);
  const [target, setTarget] = useState<ChatTarget | null>(restored?.target ?? null);
  const [loadedItems, setItems] = useState<InboxItem[]>([]);
  const [outbox, setOutbox] = useState<SendTask[]>([]);
  const [ends, setEnds] = useState<ConversationEnd[]>([]);
  const [starts, setStarts] = useState<ConversationStart[]>([]);
  const [takes, setTakes] = useState<ConversationTakeover[]>([]);
  const [joins, setJoins] = useState<ConversationJoin[]>([]);
  const [picking, setPicking] = useState(false); // 正在选群发起会话
  const [who, setWho] = useState<Who>(NOBODY);
  const [transferOpen, setTransferOpen] = useState(false);
  // 好几个人在处理、我不是其中之一（管理员、群负责人）时，转走谁的那一份；不选就按对方的组找同组那一份
  const [transferFrom, setTransferFrom] = useState<string | null>(null);
  // 同一个选人弹窗两种用法：转给同事（交出去）/ 请同事协助（自己照常处理，对方进来一起看）
  const [popMode, setPopMode] = useState<"transfer" | "assist">("transfer");
  const [colleagues, setColleagues] = useState<Staff[]>([]);
  const [transferQ, setTransferQ] = useState(""); // 转给同事弹窗里搜人
  const [remind, setRemind] = useState<Group[]>([]); // 打开工作台时分给我、还在等回复的群；回完的自动去掉
  const transferBox = useRef<HTMLDivElement>(null);
  const [moreBefore, setMoreBefore] = useState(false);
  const [moreAfter, setMoreAfter] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [focusId, setFocusId] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [nameDraft, setNameDraft] = useState<string | null>(null); // 正在填写的群名
  const [mateAsk, setMateAsk] = useState<string | null>(null); // 管理员点了哪条消息的来源标签：问是不是同事
  const [nameAsk, setNameAsk] = useState<string | null>(null); // 管理员在给哪条消息的发言人（飞书打码名）填真名
  const [card, setCard] = useState<CustomerCardData | null>(null);
  const [single, setSingle] = useState<SingleChat | null>(null); // 企业微信单聊：对方是谁、经哪个号
  const [groupTickets, setGroupTickets] = useState<TicketBrief[]>([]); // 这个群还没结的工单
  const [ticketAsk, setTicketAsk] = useState<TicketAsk | null>(null);
  // 提交升级（只对 BI 组）：这个群能不能提、还没走完的升级、正在提的、点开看的
  const [upgradeAccess, setUpgradeAccess] = useState<UpgradeAccess | null>(null);
  const [groupUpgrades, setGroupUpgrades] = useState<Upgrade[]>([]);
  const [upgradeAsk, setUpgradeAsk] = useState<{ target: ChatTarget; messageIds: string[]; editing?: Upgrade } | null>(null);
  const [upgradeOpen, setUpgradeOpen] = useState<Upgrade | null>(null);
  const [inject, setInject] = useState<{ text: string; key: number } | null>(null); // 放进输入框的文字（回执、回复客户）
  const [cardError, setCardError] = useState<string | null>(null);
  const [cardOpen, setCardOpenState] = useState(loadCardOpen);
  // 没对上客户、也没标过「不对应客户」。泡泡里都是公司同事，对不上是正常的，不提醒
  const unlinked = !!card && !card.link.customer && card.link.source !== "manual" && target?.channel !== "popo";
  const setCardOpen = (open: boolean) => {
    setCardOpenState(open);
    saveCardOpen(open);
  };
  keepForReload("conversations", { view, target: target && { channel: target.channel, group_id: target.group_id } });
  // 换群时，上一个群还在路上的请求（每 1–10 秒一次的刷新、加载更早/更新的消息）可能晚回来。
  // 每打开一次群记一个序号，请求回来时序号变了就丢掉，免得把别的群的消息、发件状态显示到当前群里
  // （12-04 企业微信陕数群里显示出钉钉中控群的消息，刷新页面才好）
  const openSeq = useRef(0);
  const hoverTimer = useRef<number | undefined>(undefined); // 鼠标停在群列表某个群上，过一会儿先去取它的聊天记录
  const loaded = useRef<{ seq: number; target: ChatTarget } | null>(null); // 现在的聊天记录是哪次打开拿到的
  // 正在刷新时又要刷新（变化检查、发送兜底、自己的操作同时来）：不再并发一份，等这次回来再补一次最新的
  const refreshing = useRef(refreshGate());
  const confirmedTransfer = useRef<string | null>(null);
  const [receipt, setReceipt] = useState<{ seq: number; id: string } | null>(null);
  const [renderedSeq, setRenderedSeq] = useState(0);
  const [reload, setReload] = useState(0);
  const retryOpening = useRef(false);
  // 兜底：只显示当前群的消息
  const items = useMemo(
    () => (target ? loadedItems.filter((i) => sameGroup(target, i.message)) : []),
    [loadedItems, target],
  );
  // 泡泡一条消息里的几张图：第 2 张起后端单存成「原编号#img1」这样的消息，这里收回原消息，和文字按原顺序放一个气泡（用户 12-18）。
  // 那张图自己有还没处理的 AI 建议的（少见）照旧单独显示，免得建议看不到
  const popoParts = useMemo(() => {
    const byExt = new Map(items.map(({ message }) => [message.external_id, message]));
    const extra = new Map<string, { n: number; m: Message }[]>();
    const hidden = new Set<string>();
    for (const { message: m, suggestion } of items) {
      const hit = m.channel === "popo" ? /^(.*)#img(\d+)$/.exec(m.external_id) : null;
      const parent = hit ? byExt.get(hit[1]) : undefined;
      if (!hit || !parent || parent.msg_type !== "text" || (suggestion && suggestion.status !== "merged")) continue;
      extra.set(parent.id, [...(extra.get(parent.id) ?? []), { n: Number(hit[2]), m }]);
      hidden.add(m.id);
    }
    const parts = new Map([...extra].map(([id, list]) => [id, list.sort((x, y) => x.n - y.n).map((x) => x.m)]));
    return { parts, hidden };
  }, [items]);
  const listRef = useRef<HTMLDivElement>(null);
  const stick = useRef(true); // 停在最底部时，图片加载完撑高了页面也保持在底部
  // 往上翻聊天记录时右下角出「回到最新」（12-09 胡耀民提）：seenId 是翻上去前看到的最后一条，之后来的算新消息
  const [away, setAway] = useState(false);
  const [seenId, setSeenId] = useState<string | null>(null);
  const scrollPlan = useRef<{ kind: "bottom" } | { kind: "keep"; height: number; top: number } | null>(null);
  const pendingJump = useRef<string | null>(null); // 查找里点的那条：聊天记录换成它前后的消息后滚过去

  // 后台的变化版本号：version 全局（群列表用），group 是当前群的（聊天记录、工单用）。下面每 2 秒问一次
  const seen = useRef<{ version: string | null; group: string | null }>({
    version: null,
    group: null,
  });
  // 群列表上次什么时候拉的、当时后台是哪个版本；后台有变化最多 GROUPS_GAP_MS 拉一次，没变化 GROUPS_IDLE_MS 兜底拉一次
  const groupsLoad = useRef<{ at: number; version: string | null; timer?: number }>({ at: 0, version: null });

  const loadGroups = useCallback((more = false) => {
    if (listOwner.current.id !== me.id || listOwner.current.view !== view) return;
    const seq = ++groupRequests.current;
    const current = () => seq === groupRequests.current && listOwner.current.id === me.id && listOwner.current.view === view;
    const pages = groupPages.current + (more ? 1 : 0);
    setLoadingGroups(true);
    const g = groupsLoad.current;
    g.at = Date.now();
    g.version = seen.current.version;
    window.clearTimeout(g.timer);
    g.timer = undefined;
    const read = async () => {
      const rows = new Map<string, Group>();
      // 同次刷新从头合并到已展开的页，额外一行只用于判断是否还有下一页。
      const size = 500;
      for (let i = 0; i < pages; i++) {
        const page = await fetchGroups(view, { offset: i * size, limit: size + 1, q: groupQuery });
        if (!current()) return;
        if (i === 0 && !groupQuery) setOverflowView(page.length > size ? view : null);
        for (const row of page.slice(0, size)) rows.set(groupKey(row), row);
        if (page.length <= size || i + 1 === pages) {
          groupPages.current = i + 1;
          setMoreGroups(page.length > size);
          break;
        }
      }
      return [...rows.values()];
    };
    read()
      .then((g) => {
        if (!current() || !g) return;
        setGroups(g);
        // 「还在等回复」的提醒跟着列表走：回完的、转走的去掉（泡泡 #91 曹俊：都回过了提醒还挂着）。
        // 「待处理」里有我名下全部没结束的会话，不在里面的就是结束或转走了
        setRemind((cur) => {
          if (!cur.length) return cur;
          return cur.flatMap((r) => {
            const now = g.find((x) => sameGroup(x, r));
            if (!now) return view === "todo" && !groupQuery ? [] : [r];
            return handledBy(now, me.id) && now.pending_count > 0 ? [now] : [];
          });
        });
        setError(null);
      })
      .catch((e: Error) => { if (current()) setError(e.message); })
      .finally(() => { if (current()) setLoadingGroups(false); });
  }, [view, me.id, groupQuery]);

  const toggleStar = async (group: Group) => {
    const key = groupKey(group);
    if (submitting.current.has(key)) return;
    submitting.current.add(key);
    setStarBusy(new Set(submitting.current));
    try {
      const result = await setGroupStar(group.channel, group.group_id, !group.starred);
      if (listOwner.current.id !== me.id) return;
      // 写入前已发出的列表请求可能带旧星标，作废后按当前页签重新核实。
      groupRequests.current++;
      setGroups((rows) => rows.flatMap((row) => groupKey(row) !== key ? [row] :
        listOwner.current.view === "starred" && !result.starred ? [] : [{ ...row, starred: result.starred }]));
      latest.current.loadGroups();
    } catch (e) {
      if (listOwner.current.id === me.id) {
        notify((e as Error).message);
        latest.current.loadGroups();
      }
    } finally {
      submitting.current.delete(key);
      setStarBusy(new Set(submitting.current));
    }
  };

  // 打开页面、换了「待处理 / 全部…」马上拉；之后由下面的变化检查拉（标签页在后台时等切回来再拉）
  const liveNow = useRef(live);
  liveNow.current = live;
  useLayoutEffect(() => {
    groupPages.current = 1;
    setMoreGroups(false);
    setGroups([]);
    if (liveNow.current) loadGroups();
    return () => { groupRequests.current++; };
  }, [loadGroups]);

  // 从工单页跳回来：打开那个群，AI 写好的回复放进输入框
  useEffect(() => {
    if (!jump) return;
    setTarget((cur) => (sameGroup(cur, jump) ? cur : { channel: jump.channel, group_id: jump.group_id }));
    setInject(jump.reply ? { text: jump.reply, key: jump.key } : null);
  }, [jump]);

  const ticketsFor = useRef<ChatTarget | null>(null); // 请求回来时已经换了群，就不用它
  const loadGroupTickets = useCallback(() => {
    ticketsFor.current = target;
    if (!target) return setGroupTickets([]);
    const t = target;
    fetchGroupTickets(t.channel, t.group_id)
      .then((list) => ticketsFor.current === t && setGroupTickets(list))
      .catch(() => {});
  }, [target]);

  useEffect(() => {
    setGroupTickets([]);
    loadGroupTickets();
  }, [loadGroupTickets]);

  const upgradesFor = useRef<ChatTarget | null>(null);
  const loadGroupUpgrades = useCallback(() => {
    upgradesFor.current = target;
    if (!target) return setGroupUpgrades([]);
    const t = target;
    fetchUpgradeAccess(t.channel, t.group_id)
      .then((a) => {
        if (upgradesFor.current !== t) return;
        setUpgradeAccess(a);
        if (!a.allowed) return setGroupUpgrades([]);
        return listUpgrades("all", t).then((list) => upgradesFor.current === t && setGroupUpgrades(list.filter(isOpen)));
      })
      .catch(() => {});
  }, [target]);

  useEffect(() => {
    setUpgradeAccess(null);
    setGroupUpgrades([]);
    loadGroupUpgrades();
  }, [loadGroupUpgrades]);
  // 升级的进度在 BI运维任务里变，不跟着群消息走：开着这个群时每分钟看一次
  useVisibleInterval(loadGroupUpgrades, 60_000, active && !!target && !!upgradeAccess?.allowed);

  const openUpgrade = (u: Upgrade) => {
    setUpgradeOpen(u);
    fetchUpgrade(u.id)
      .then(async (full) => {
        setUpgradeOpen((cur) => (cur?.id === full.id ? full : cur));
        if (full.status === "approved" && full.change_id && isOpen(full)) {
          const fresh = await refreshUpgrade(full.id)
            .then(() => fetchUpgrade(full.id))
            .catch(() => null);
          if (fresh) setUpgradeOpen((cur) => (cur?.id === fresh.id ? fresh : cur));
        }
      })
      .catch(() => {});
  };
  const upgradeChanged = (u: Upgrade) => {
    setUpgradeOpen((cur) => (cur?.id === u.id ? { ...u, events: u.events ?? cur.events } : cur));
    fetchUpgrade(u.id)
      .then((full) => setUpgradeOpen((cur) => (cur?.id === full.id ? full : cur)))
      .catch(() => {});
    loadGroupUpgrades();
  };

  // 打开一个群：显示最新的 50 条
  useEffect(() => {
    const seq = ++openSeq.current;
    const gate = refreshGate();
    refreshing.current = gate;
    retryOpening.current = false;
    seen.current.group = null;
    loaded.current = null;
    setNameDraft(null);
    setTransferOpen(false);
    setMateAsk(null);
    if (!target) return;
    const key = snapshotKey(me.id, target);
    const snap = snapshots.get(key);
    setItems(snap?.items ?? []);
    setOutbox(snap?.outbox ?? []);
    setEnds(snap?.ends ?? []);
    setStarts(snap?.starts ?? []);
    setTakes(snap?.takes ?? []);
    setJoins(snap?.joins ?? []);
    setWho(snap?.who ?? NOBODY);
    setSingle(snap?.single ?? null);
    setMoreBefore(snap?.moreBefore ?? false);
    setMoreAfter(snap?.moreAfter ?? false);
    setFocusId(null);
    setAway(false);
    setSeenId(null);
    setLoading(!snap); // 看过的群先显示上次的，取到最新的再换上
    if (snap) scrollPlan.current = { kind: "bottom" };
    let read = takePrefetched(me.id, target) ?? readLatest(target);
    let closed = false;
    const opening = read.p.catch((e) => {
      if (closed || !canRetryRead(e) || document.hidden) throw e;
      read = readLatest(target);
      return read.p;
    });
    chatLoading(target.channel, target.group_id, opening); // 同一个群的其他几项等它回来再取
    opening
      .then((c) => {
        if (openSeq.current !== seq) return; // 已经换了群
        loaded.current = { seq, target };
        setRenderedSeq(seq);
        setReceipt(c.unread_transfer ? { seq, id: c.unread_transfer } : null);
        // 先显示了上次的记录、人已经往上翻了：换成最新的时不把他拽回底部
        const el = listRef.current;
        if (!snap || !el || el.scrollHeight - el.scrollTop - el.clientHeight < 60) scrollPlan.current = { kind: "bottom" };
        setItems(c.items);
        setOutbox(c.outbox);
        setEnds(c.ends);
        setStarts(c.starts ?? []);
        setTakes(c.takeovers ?? []);
        setJoins(c.joins ?? []);
        setWho(whoOf(c));
        setSingle(c.single ?? null);
        setMoreBefore(c.has_more_before);
        setMoreAfter(c.has_more_after);
        setError(null);
      })
      .catch((e: Error) => {
        if (openSeq.current !== seq) return;
        retryOpening.current = canRetryRead(e);
        setError(e.name === "AbortError" ? "加载超时，请重新打开会话" : e.message);
        if (snap) {
          // 打不开了（如转给了别人）：不再显示上次存的记录
          snapshots.delete(key);
          setItems([]);
          setOutbox([]);
        }
      })
      .finally(() => openSeq.current === seq && setLoading(false));
    return () => {
      closed = true;
      ++openSeq.current;
      read.request.abort();
      gate.request?.abort();
      window.clearTimeout(gate.retry);
    };
  }, [target, me.id, reload]);

  // 记下当前群显示的聊天记录（取到最新的之后的），切回来时先显示
  useEffect(() => {
    const at = loaded.current;
    if (!target || !at || !sameGroup(at.target, target) || at.seq !== openSeq.current) return;
    const key = snapshotKey(me.id, target);
    snapshots.delete(key); // 放到最后：最近看的最后删
    snapshots.set(key, { items, outbox, ends, starts, takes, joins, who, single, moreBefore, moreAfter });
    while (snapshots.size > SNAPSHOT_MAX) snapshots.delete(snapshots.keys().next().value as string);
  }, [target, me.id, items, outbox, ends, starts, takes, joins, who, single, moreBefore, moreAfter]);

  // 客户档案：换群时加载；同步一小时一次，开着的群每 5 分钟重新取一次
  const cardFor = useRef<ChatTarget | null>(null); // 档案请求回来时已经换了群，就不用它
  const loadCard = useCallback(() => {
    cardFor.current = target;
    if (!target) return;
    fetchCustomerCard(target.channel, target.group_id)
      .then((c) => {
        if (cardFor.current !== target) return;
        setCard(c);
        setCardError(null);
      })
      .catch((e: Error) => cardFor.current === target && setCardError(e.message));
  }, [target]);

  useEffect(() => {
    setCard(null);
    setCardError(null);
    loadCard();
    const t = setInterval(() => !document.hidden && loadCard(), 300_000); // 标签页在后台时不拉
    return () => clearInterval(t);
  }, [loadCard]);

  useLayoutEffect(() => {
    const jump = pendingJump.current;
    if (jump) {
      pendingJump.current = null;
      const row = document.getElementById(`m-${jump}`);
      if (row) flashRow(row);
      else notify("这条是工作台发出的消息，显示在发出记录里");
    }
    const el = listRef.current;
    const plan = scrollPlan.current;
    if (!el || !plan) return;
    scrollPlan.current = null;
    if (plan.kind === "bottom") el.scrollTop = el.scrollHeight;
    else el.scrollTop = plan.top + (el.scrollHeight - plan.height);
  }, [items, outbox]);

  /** 现在显示的聊天记录是当前这个群的：返回这次打开的序号，请求回来时拿它比；刚换了群、记录还没换过来时返回 null */
  const openedSeq = () => {
    const at = loaded.current;
    return target && items.length && at && sameGroup(at.target, target) ? at.seq : null;
  };

  const loadOlder = async () => {
    const seq = openedSeq();
    if (!target || seq === null) return;
    const el = listRef.current;
    try {
      const c = await fetchConversation(target.channel, target.group_id, { before: items[0].message.id });
      if (openSeq.current !== seq) return;
      if (el) scrollPlan.current = { kind: "keep", height: el.scrollHeight, top: el.scrollTop };
      setItems((prev) => [...c.items, ...prev]);
      setEnds(c.ends);
      setStarts(c.starts ?? []);
      setTakes(c.takeovers ?? []);
        setJoins(c.joins ?? []);
      setMoreBefore(c.has_more_before);
    } catch (e) {
      if (openSeq.current === seq) notify(`加载失败：${(e as Error).message}`);
    }
  };

  /** 查找聊天记录时点了一条：已经显示着就滚过去，没加载到就换成它前后的消息（往下有「回到最新」） */
  const jumpTo = async (id: string) => {
    const seq = openedSeq();
    if (!target || seq === null) return;
    const row = document.getElementById(`m-${id}`);
    if (row) return flashRow(row);
    try {
      const c = await fetchConversation(target.channel, target.group_id, { anchor: id, limit: 60 });
      if (openSeq.current !== seq) return;
      pendingJump.current = id;
      stick.current = false;
      scrollPlan.current = null;
      setItems(c.items);
      setOutbox(c.outbox);
      setEnds(c.ends);
      setStarts(c.starts ?? []);
      setTakes(c.takeovers ?? []);
      setJoins(c.joins ?? []);
      setMoreBefore(c.has_more_before);
      setMoreAfter(c.has_more_after);
    } catch (e) {
      if (openSeq.current === seq) notify(`跳转失败：${(e as Error).message}`);
    }
  };

  const loadNewer = async () => {
    const seq = openedSeq();
    if (!target || seq === null) return;
    try {
      const c = await fetchConversation(target.channel, target.group_id, { after: items[items.length - 1].message.id });
      if (openSeq.current !== seq) return;
      setItems((prev) => [...prev, ...c.items]);
      setOutbox(c.outbox);
      setEnds(c.ends);
      setStarts(c.starts ?? []);
      setTakes(c.takeovers ?? []);
        setJoins(c.joins ?? []);
      setMoreAfter(c.has_more_after);
    } catch (e) {
      if (openSeq.current === seq) notify(`加载失败：${(e as Error).message}`);
    }
  };

  // 刷新已加载的最近 100 条（AI 建议会变）和发件状态，停在最新处时顺便带上新消息
  const refresh = useCallback(
    async (toBottom = false, version?: string) => {
      const at = loaded.current;
      if (!target || !at || !sameGroup(at.target, target) || renderedSeq !== at.seq) return; // 刚换了群：等打开完再刷新
      const gate = refreshing.current;
      const sameVersion = version !== undefined && gate.version === version;
      if (version !== undefined) gate.version = version;
      if (gate.request) {
        if (sameVersion) return; // 版本没变时等待本次详情即可
        gate.again = true;
        gate.toBottom ||= toBottom;
        return;
      }
      window.clearTimeout(gate.retry);
      const requested = gate.version;
      const request = new AbortController();
      gate.request = request;
      const timeout = window.setTimeout(() => request.abort(), 8000);
      const seq = at.seq;
      const start = Math.max(0, items.length - 100);
      const count = items.length - start;
      try {
        // 从已显示的最早那条往后取（older: 0），不再多查一倍用不上的更早消息；停在最新处时多带 10 条新消息
        const anchorId = items[start]?.message.id;
        const c = await fetchConversation(target.channel, target.group_id, anchorId ? {
          signal: request.signal,
          anchor: anchorId,
          older: 0,
          limit: Math.min(200, count + (moreAfter ? 0 : 10)),
        } : { signal: request.signal });
        if (openSeq.current !== seq || request.signal.aborted) return;
        const from = anchorId ? c.items.findIndex((i) => i.message.id === anchorId) : 0;
        if (from < 0) throw new Error("刷新时未找到原消息");
        gate.failures = 0;
        gate.blocked = undefined;
        setReceipt(c.unread_transfer ? { seq, id: c.unread_transfer } : null);
        if (requested !== undefined) seen.current.group = requested;
        let fresh = c.items.slice(from);
        if (moreAfter) fresh = fresh.slice(0, count); // 没停在最新处，只更新已显示的
        const el = listRef.current;
        const atBottom = !!el && el.scrollHeight - el.scrollTop - el.clientHeight < 60;
        if (toBottom || (atBottom && (fresh.length > count || c.outbox.length !== outbox.length)))
          scrollPlan.current = { kind: "bottom" };
        setItems((prev) => {
          // 翻页可能在刷新途中补进更早消息，不能用请求时的下标截掉新插入的行。
          if (!anchorId) return prev.length ? prev : fresh;
          const anchor = prev.findIndex((i) => i.message.id === anchorId);
          return anchor < 0 ? prev : [...prev.slice(0, anchor), ...fresh];
        });
        setOutbox(c.outbox);
        setEnds(c.ends);
        setStarts(c.starts ?? []);
        setTakes(c.takeovers ?? []);
        setJoins(c.joins ?? []);
        setWho(whoOf(c));
        setSingle(c.single ?? null);
        if (!moreAfter) setMoreAfter(c.has_more_after);
      } catch (e) {
        if (openSeq.current !== seq) return;
        // 会话被转给了别人、或被别人「我来接」接走了，这个群已经不归我了
        const why = (e as Error).message;
        if (why === "这个群没有分给你" || why.startsWith("这个群已被")) {
          setTarget(null);
          notify(why.startsWith("这个群已被") ? why : "这个群已经转给别人处理了");
        } else if (!canRetryRead(e)) {
          gate.again = false;
          gate.blocked = requested; // 权限拒绝不自动重试，也不能标记为同步成功
        } else if (liveNow.current && !document.hidden && ++gate.failures === 1) {
          gate.retry = window.setTimeout(() => {
            if (openSeq.current === seq && liveNow.current && !document.hidden) latest.current.refresh();
          }, 450);
        }
      } finally {
        window.clearTimeout(timeout);
        gate.request = null;
        if (gate.again && openSeq.current === seq) {
          const down = gate.toBottom;
          gate.again = gate.toBottom = false;
          window.setTimeout(() => { if (openSeq.current === seq) latest.current.refresh(down); }, 0); // 用最新的聊天记录状态再刷一次
        }
      }
    },
    [target, items, moreAfter, outbox.length, notify, renderedSeq],
  );

  // 撤回有了结果：提示一次（只提示这次打开页面后变化的）
  const app = target ? CHANNEL_LABEL[target.channel] : "群";
  const recallSeen = useRef(new Map<string, string | null | undefined>());
  useEffect(() => {
    for (const t of outbox) {
      const before = recallSeen.current.get(t.id);
      recallSeen.current.set(t.id, t.recall_status);
      if (before !== "queued" && before !== "recalling") continue;
      if (t.recall_status === "recalled") notify(`已在${app}里撤回`);
      else if (t.recall_status === "partial" || t.recall_status === "failed")
        notify(`撤回没完成：${t.recall_error ?? `请到${app}群里看一下`}`);
    }
  }, [outbox, notify, app]);

  // 发出去了、但有人没 @ 上：提示一次（气泡上也一直写着，直到它出现在聊天记录里）
  const warned = useRef(new Set<string>());
  useEffect(() => {
    for (const t of outbox) {
      if (t.status !== "sent" || !t.warning || warned.current.has(t.id)) continue;
      warned.current.add(t.id);
      if (t.finished_at && Date.now() - new Date(t.finished_at).getTime() < 60_000)
        notify(pendingFiles(target?.channel, t) ? `发送结果待核实。${t.warning}` : `已发出。${t.warning}`);
    }
  }, [outbox, notify, target?.channel]);

  const sending = outbox.some(
    (t) => t.status === "queued" || t.status === "sending" || t.recall_status === "queued" || t.recall_status === "recalling",
  );
  useEffect(() => {
    if (!live) return;
    // 平时和发送时都靠下面的变化检查（发送时每秒问一次），这里只是兜底
    const t = setInterval(() => refresh(), sending ? SENDING_REFRESH_MS : REFRESH_IDLE_MS);
    return () => clearInterval(t);
  }, [refresh, sending, live]);

  // 每 2 秒问一次后台有没有新变化：全局有变化才重拉群列表（最多 4 秒一次），当前群有变化才重拉它的聊天记录和工单，
  // 新消息几秒内就能看到；有消息正在发送时每秒问一次，发完马上显示「已发出」。
  // 会话页不是当前页、标签页切到后台时不问；切回来马上问一次，期间有变化就补拉。
  const latest = useRef({ refresh, loadGroups, loadGroupTickets, sending });
  latest.current = { refresh, loadGroups, loadGroupTickets, sending };

  // 预取、缓存和隐藏页不确认。只确认本次打开且成功渲染的那一次转交。
  useEffect(() => {
    if (!live || !target || !receipt || renderedSeq !== receipt.seq || loading) return;
    let cancelled = false;
    let timer: number | undefined;
    const confirm = (attempt: number) => {
      if (cancelled || confirmedTransfer.current === receipt.id || document.hidden || !liveNow.current || openSeq.current !== receipt.seq ||
          !listRef.current?.getClientRects().length) return;
      readTransfer(receipt.id).then(() => {
        confirmedTransfer.current = receipt.id;
        if (cancelled) return;
        setReceipt((cur) => cur?.id === receipt.id ? null : cur);
        latest.current.loadGroups();
      }).catch(() => {
        if (!cancelled && attempt < 2) timer = window.setTimeout(() => confirm(attempt + 1), 1500 * (attempt + 1));
      });
    };
    const frame = requestAnimationFrame(() => confirm(0));
    return () => {
      cancelled = true;
      cancelAnimationFrame(frame);
      window.clearTimeout(timer);
    };
  }, [live, target, renderedSeq, loading, receipt?.id, receipt?.seq]);

  // 预取的首屏与首次版本查询并行，谁先返回都不能拿新版本给旧画面作标记。
  // 首屏没有携带对应版本，等该次打开渲染后补读一次，涵盖旧成稿和空会话。
  const [firstVersion, setFirstVersion] = useState<{ seq: number; value: string } | null>(null);
  useEffect(() => {
    const gate = refreshing.current;
    if (!live || gate.opened || renderedSeq !== openSeq.current || firstVersion?.seq !== renderedSeq) return;
    gate.opened = true;
    void refresh(false, firstVersion.value);
  }, [live, renderedSeq, firstVersion, items, refresh]);

  useEffect(() => {
    if (!live) return;
    let stopped = false;
    let request: AbortController | undefined;
    let timer: number | undefined;
    const seq = openSeq.current;
    let missed = false;
    const check = async () => {
      if (stopped || document.hidden || request) return;
      const controller = new AbortController();
      request = controller;
      const timeout = window.setTimeout(() => controller.abort(), 4000);
      try {
        const { version, group } = await fetchUpdates(target, controller.signal);
        if (stopped || controller.signal.aborted || openSeq.current !== seq) return;
        const s = seen.current;
        s.version = version;
        const g = groupsLoad.current;
        if (g.version === null && g.at) g.version = version;
        if (Date.now() - g.at >= GROUPS_IDLE_MS || version !== g.version) {
          const wait = g.at + GROUPS_GAP_MS - Date.now();
          if (wait <= 0) latest.current.loadGroups();
          else if (g.timer === undefined) g.timer = window.setTimeout(() => latest.current.loadGroups(), wait);
        }
        if (target && group !== undefined) {
          const gate = refreshing.current;
          if (!gate.opened) {
            setFirstVersion({ seq, value: group });
          } else if (group !== gate.blocked && (group !== s.group || missed)) {
            if (gate.version !== group) latest.current.loadGroupTickets();
            // 只有详情成功后才推进已同步版本，失败时相同版本也会重取。
            void latest.current.refresh(false, group);
          }
        }
        missed = false;
      } catch {
        missed = true; // 下一次成功时主动核实详情。
      } finally {
        window.clearTimeout(timeout);
        if (!stopped && request === controller) {
          request = undefined;
          timer = window.setTimeout(check, latest.current.sending ? SENDING_CHECK_MS : 2_000);
        }
      }
    };
    const recover = () => {
      if (stopped || document.hidden) return;
      window.clearTimeout(timer);
      request?.abort();
      request = undefined;
      if (target && retryOpening.current) {
        setReload((n) => n + 1);
        return;
      }
      if (target && loaded.current && refreshing.current.opened) {
        refreshing.current.request?.abort();
        void latest.current.refresh();
      }
      void check();
    };
    window.addEventListener("online", recover);
    window.addEventListener("pageshow", recover);
    if (target && (loaded.current || retryOpening.current)) recover();
    else void check();
    return () => {
      stopped = true;
      request?.abort();
      window.removeEventListener("online", recover);
      window.removeEventListener("pageshow", recover);
      window.clearTimeout(timer);
      window.clearTimeout(groupsLoad.current.timer);
      groupsLoad.current.timer = undefined;
    };
  }, [live, target, me.id, reload]);

  const changed = () => {
    refresh(true);
    loadGroups();
  };

  const saveName = async () => {
    if (!target || nameDraft === null || !nameDraft.trim()) return;
    setBusy(true);
    try {
      const r = await setGroupName(target.channel, target.group_id, nameDraft);
      notify(r.duplicate ? `群名已保存。还有别的群也叫「${r.name}」，为防发错群，这些群不能自动发送` : "群名已保存");
      setNameDraft(null);
      changed();
    } catch (e) {
      notify(`保存失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  // 结束会话：点了就结束，不再二次确认。没回复的客户消息不再提醒，客户再发消息时这个群重新回到待处理。
  // 问题没解决的，结束后在会话顶部点「转工单」照样能建
  const endGroup = async (g: ChatTarget) => {
    setBusy(true);
    try {
      const r = await endConversation(g.channel, g.group_id);
      notify(
        !r.ended_at
          ? `你这一份结束了${r.handed_to ? `，${r.handed_to} 还在处理` : ""}`
          : r.closed_count
          ? `会话已结束，${r.closed_count} 条没回复的消息不再提醒。没解决的可以在会话顶部点「转工单」`
          : "会话已结束",
      );
      // 替别人处理的群，结束后就不归我了
      const g2 = groups.find((x) => sameGroup(x, g));
      const mine = admin || g2?.owner?.id === me.id || (sameGroup(target, g) && who.owner?.id === me.id);
      if (sameGroup(target, g)) {
        if (mine) refresh(true);
        else setTarget(null);
      }
    } catch (e) {
      notify(`结束失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
      loadGroups();
    }
  };

  // 转给同事：打开时取最新的成员在线情况和手上会话数
  const openTransfer = (mode: "transfer" | "assist" = "transfer") => {
    setPopMode(mode);
    setTransferOpen(true);
    setTransferQ("");
    setTransferFrom(null);
    fetchStaff()
      .then(setColleagues)
      .catch((e: Error) => notify(`加载同事失败：${e.message}`));
  };

  // 「我来接」：群负责人等看得到这个群、但会话在别人手上时，直接接过来（对方收到提醒）
  const takeOver = async () => {
    if (!target) return;
    setBusy(true);
    try {
      const { previous } = await takeOverConversation(target.channel, target.group_id);
      notify(previous ? `已接过来，${previous.name} 那边会收到提醒` : "这次会话由你处理");
      setTransferOpen(false);
      refresh();
      loadGroups();
    } catch (e) {
      notify(`接手失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  // 「拉 X 一起处理」：群里该有人处理、现在没人的组（那个组的人自己点就是「我也来处理」）
  const invite = async (team: TeamBrief, self: boolean) => {
    if (!target) return;
    setBusy(true);
    try {
      const who2 = await inviteToConversation(target.channel, target.group_id, team.id, self ? me.id : undefined);
      notify(self ? `你加入了，处理${team.name}这边` : `已拉 ${who2.name} 一起处理${team.name}这边，他会收到提醒`);
      setTransferOpen(false);
      refresh();
      loadGroups();
    } catch (e) {
      notify(`没拉成：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  // 两边都要的一轮，对方回过了：我这边不用回。上面的提示条一次点掉所有轮次（泡泡 #69 姜瑜：共 2 轮时点掉一轮还剩一轮，像关不掉）
  const skipSide = async (...sugs: Suggestion[]) => {
    setBusy(true);
    try {
      for (const sug of sugs) await markSideDone(sug.id);
      changed();
    } catch (e) {
      notify(`操作失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  // 点名请同事协助（泡泡 #57，像七鱼的申请协助）
  const askAssist = async (to: Staff) => {
    if (!target) return;
    setBusy(true);
    try {
      await assistConversation(target.channel, target.group_id, to.id);
      notify(`已请${to.name}协助，对方会收到提醒`);
      setTransferOpen(false);
      refresh();
      loadGroups();
    } catch (e) {
      notify(`没请成：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  const transfer = async (to: Staff) => {
    if (!target) return;
    setBusy(true);
    try {
      await assignConversation(target.channel, target.group_id, to.id, transferFrom ?? undefined);
      notify(to.id === me.id ? "这次会话由你处理" : `已转给${to.name}`);
      setTransferOpen(false);
      if (admin || who.owner?.id === me.id || to.id === me.id) refresh();
      else setTarget(null); // 转走以后就不归我了
      loadGroups();
    } catch (e) {
      notify(`转交失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    if (!transferOpen) return;
    const onDown = (e: MouseEvent) => {
      if (!transferBox.current?.contains(e.target as Node)) setTransferOpen(false);
    };
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setTransferOpen(false);
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [transferOpen]);

  // 打开工作台、或从「离开」切回「在线」时，提醒分给我、还在等回复的群（包括我不在时分来的）
  useEffect(() => {
    if (me.status !== "online") return;
    fetchGroups("todo")
      .then((g) => setRemind(g.filter((x) => handledBy(x, me.id) && x.pending_count > 0)))
      .catch(() => {});
  }, [me.status, me.id]);

  const openTicketDialog = (source: TicketSource, g: ChatTarget, opts: { suggestionId?: string | null; messageIds?: string[] } = {}) => {
    const name = groups.find((x) => sameGroup(x, g))?.group_name ?? (sameGroup(target, g) ? groupName : null);
    setTicketAsk({
      source,
      target: g,
      groupName: name ?? null,
      suggestionId: opts.suggestionId ?? null,
      messageIds: opts.messageIds ?? [],
    });
  };

  const ticketDone = (ask: TicketAsk, r: TicketDone) => {
    setTicketAsk(null);
    onTicketsChanged?.();
    if (sameGroup(target, ask.target)) {
      if (r.receipt) setInject({ text: r.receipt, key: Date.now() });
      refresh();
      loadGroupTickets();
    }
    if (r.receipt && sameGroup(target, ask.target))
      notify(`${r.linked ? `已挂到 ${r.ticket.number}` : `已建工单 ${r.ticket.number}`}。给客户的回执已放进输入框，看过按发送就发出`);
  };

  const taskAction = async (task: SendTask, kind: TaskAction, agentId?: string) => {
    setBusy(true);
    try {
      if (kind === "resend") await resendTask(task.id, agentId);
      else if (kind === "cancel") await cancelTask(task.id);
      else if (kind === "recall") await recallTask(task.id);
      else await dismissTask(task.id);
      changed();
    } catch (e) {
      if (e instanceof ConfirmAgentError) return e;
      notify(`操作失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  // 直接改已发出的钉钉、飞书消息：文字里还在的「@名字」照旧 @，删掉的就不 @ 了
  const editTask = async (task: SendTask, text: string): Promise<boolean> => {
    const content = text.trim();
    const kept: MentionRef[] = [];
    let pos = 0;
    for (const m of task.mentions ?? []) {
      const at = content.indexOf("@" + m.name, pos);
      if (at < 0) continue;
      kept.push(m);
      pos = at + 1 + m.name.length;
    }
    setBusy(true);
    try {
      await editSentTask(task.id, content, kept);
      notify("群里的原消息已改好");
      changed();
      return true;
    } catch (e) {
      notify(`修改失败：${(e as Error).message}`);
      return false;
    } finally {
      setBusy(false);
    }
  };

  // 撤回后「重新编辑」：内容放回输入框；回的那条客户消息已回到待回复，切到它
  const [refill, setRefill] = useState<{
    text: string;
    attachments: Attachment[];
    suggestionId: string | null;
    quote?: QuoteBrief | null;
    seq: number;
  } | null>(null);
  const reedit = (t: SendTask) => {
    if (t.suggestion_id) setFocusId(t.suggestion_id);
    setRefill((prev) => ({
      text: t.content,
      attachments: t.attachments,
      suggestionId: t.suggestion_id,
      quote: t.quote ?? null,
      seq: (prev?.seq ?? 0) + 1,
    }));
  };

  const reopenOne = async (s: Suggestion) => {
    setBusy(true);
    try {
      await reopen(s.id);
      setFocusId(s.id);
      changed();
    } catch (e) {
      notify(`操作失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  // 我刚回复的、AI 建议沉淀成知识的：在输入框上方提示一次
  const proposal = useMemo(
    () =>
      [...items].reverse().find((i) => i.suggestion?.candidate?.status === "proposed" && i.suggestion.handled_by === me.name) ?? null,
    [items, me.name],
  );

  // 待回复的客户消息：默认处理最新的一条，点气泡上的标签可以换
  const open = useMemo(() => items.filter((i) => i.suggestion && OPEN.includes(i.suggestion.status)), [items]);
  // 已先接住、等正式答复的：没有待回复时建议卡显示最近一条，AI 建议接着用，正式答复发出后挂回这一轮
  const awaiting = useMemo(() => items.filter((i) => i.suggestion?.awaiting_answer), [items]);

  // 引用回复：点某条消息的「引用」，放到输入框上方；是待回复的客户消息就顺便切到它
  const [quoteReq, setQuoteReq] = useState<{ quote: QuoteBrief; seq: number } | null>(null);
  /** 管理员把发言人标成同事（按我方处理）或认定不是同事（按客户处理），对所有群生效 */
  const markMate = async (m: Message, yes: boolean) => {
    setBusy(true);
    try {
      if (yes) {
        const out = await addColleague(m.channel, m.sender_id, m.sender_name ?? "");
        notify(out.closed ? `已标成同事，以前把他当成客户生成的 ${out.closed} 条建议已收起` : "已标成同事，之后他说的话按我方处理");
      } else {
        await markNotColleague(m.channel, m.sender_id, m.sender_name ?? "");
        notify("已改为按客户处理，之后他说的话会生成 AI 建议");
      }
      setMateAsk(null);
      await refresh();
    } catch (e) {
      notify(`没改成：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  /** 管理员给飞书打码名、泡泡邮箱前缀的人填真名，对所有群、以前的消息都生效 */
  const fillName = async (m: Message, name: string) => {
    setBusy(true);
    try {
      const out = await setSenderAlias(m.channel, m.sender_id, name);
      notify(`已改成「${out.name}」${out.changed ? `，以前的 ${out.changed} 条消息也改好了` : ""}`);
      setNameAsk(null);
      await refresh();
    } catch (e) {
      notify(`没改成：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  // 点头像 @ 他：输入框光标处插入「@名字 」；atIds 是群成员名单里能 @ 的人（null 是名单还没拿到）
  const [atReq, setAtReq] = useState<{ message: Message; seq: number } | null>(null);
  const [atIds, setAtIds] = useState<Set<string> | null>(null);
  const atMessage = (m: Message) => setAtReq((prev) => ({ message: m, seq: (prev?.seq ?? 0) + 1 }));
  const viewImage = useImageViewer();

  const quoteMessage = (m: Message, suggestion?: Suggestion | null) => {
    setQuoteReq((prev) => ({ quote: briefOf(m, senderName(m)), seq: (prev?.seq ?? 0) + 1 }));
    if (suggestion && open.some((i) => i.suggestion?.id === suggestion.id)) setFocusId(suggestion.id);
  };
  // 点引用块：在已加载的聊天记录里找到被引用的那条，滚过去闪一下
  const flash = (el: HTMLElement) => {
    el.classList.remove("flash");
    void el.offsetWidth; // 连点两次也重新闪
    el.classList.add("flash");
    window.setTimeout(() => el.classList.remove("flash"), 1800);
  };
  const jumpToQuoted = (q: ParsedQuote, from: Message) => {
    const messages = items.map((i) => i.message);
    // 知道引用的是哪一条（工作台里发的、钉钉、飞书，泡泡 #89 #90）：在已加载的里直接跳过去；更早的图片直接打开大图
    if (from.quoted_id) {
      const el = document.getElementById(`m-${from.quoted_id}`);
      if (el) {
        el.scrollIntoView({ block: "center", behavior: "smooth" });
        flash(el);
        return;
      }
      const att = from.quoted_attachment;
      if (att && isImage(att)) return viewImage(att);
      return notify("被引用的那条在更早的聊天记录里，往上加载更早的消息可以看到");
    }
    // 引用的是图片、视频、文件（泡泡 #81）：企业微信不说是哪一条，按这个人前面发的同类消息找，几条都可能时都闪一下
    const kind = quotedMediaKind(q.quoted);
    if (kind) {
      const els = findQuotedMedia(messages, q, from.sent_at)
        .map((m) => document.getElementById(`m-${m.id}`))
        .filter((el): el is HTMLElement => !!el);
      const [unit, what] = kind === "image" ? ["张", "图片"] : kind === "video" ? ["段", "视频"] : ["个", "文件"];
      if (!els.length)
        return notify(`企业微信没说引用的是哪一${unit}${what}，已加载的聊天记录里 7 天内${q.who ? ` ${q.who} ` : ""}没发过${what}，可以往上加载更早的消息看看`);
      els[0].scrollIntoView({ block: "center", behavior: "smooth" });
      els.forEach(flash);
      if (els.length > 1) notify(`企业微信没说引用的是哪一${unit}${what}，${q.who ? `${q.who} ` : ""}前面发的这 ${els.length} ${unit}都可能，已都闪一下`);
      return;
    }
    const found = findQuoted(messages, q, from.sent_at);
    const el = found && document.getElementById(`m-${found.id}`);
    if (!el) return notify("被引用的那条不在已加载的聊天记录里，可以往上加载更早的消息再找");
    el.scrollIntoView({ block: "center", behavior: "smooth" });
    flash(el);
  };
  // 工作台发出的消息在聊天记录里认出来了：撤回等放在那条消息下面（under：消息 id → 任务），不再单独显示一份；
  // 只认出一部分的（比如文字回来了、图片还没回来）先照旧单独显示，已回来的那几条先不显示（hidden）
  const sentCopies = useMemo(() => {
    const shown = new Set(items.map((i) => i.message.id));
    const under = new Map<string, SendTask>();
    const hidden = new Set<string>();
    for (const t of outbox) {
      const ids = t.message_ids ?? [];
      if (t.landed) {
        const last = [...ids].reverse().find((id) => shown.has(id));
        if (last) under.set(last, t);
      } else ids.forEach((id) => hidden.add(id));
    }
    // 每条认出来的消息是谁在工作台发的（图片加文字的一次发送有好几条）
    const by = new Map<string, string>();
    for (const t of outbox) if (t.landed && t.created_by) (t.message_ids ?? []).forEach((id) => by.set(id, t.created_by!));
    return { under, hidden, by, bubbles: outbox.filter((t) => !t.landed) };
  }, [items, outbox]);
  // 按号分左右（泡泡 #44 楚展航、用户 12-18 定）：自己组用的号发的放右边，不管是组里哪位同事用它发的
  // （中台技术支持看平台-小帆、中台运维看平台-小数、BI 看小易）；自己借别组的号发的、自己的企业微信号说的也放右边。
  // 别的组的号放左边、换个底色标「我方·组名」，同事自己的号放左边标「内」，都保留「由 X 在工作台发出」
  const isMine = (m: Message) => {
    if (m.from_customer) return false;
    if (m.own_account) return true;
    const by = m.sent_by ?? sentCopies.by.get(m.id);
    if (by) return by === me.name;
    return !m.our_account && !!m.sender_name && m.sender_name === me.name;
  };
  // 企业微信电脑端的引用只写「回复: 原话」不带名字：工作台发的按发送记录，别的在聊天记录里找到原消息，补上是谁
  const quoteWho = useMemo(() => {
    const out = new Map<string, string>();
    const messages = items.map((i) => i.message);
    for (const m of messages) {
      const q = m.msg_type === "text" ? parseQuote(m.content) : null;
      if (!q || q.who) continue;
      const quoted = sentCopies.under.get(m.id)?.quote?.sender_name;
      const found = quoted ? null : findQuoted(messages, q, m.sent_at);
      const who = quoted ?? (found && senderName(found));
      if (who) out.set(m.id, who);
    }
    return out;
  }, [items, sentCopies]);
  // 引用的是图片：这个人 7 天内只发过一张时，引用块里带上这张的缩略图（泡泡 #81；企业微信不说是哪一张，几张都可能时只写张数）。
  // 知道是哪一条的（工作台里发的、钉钉、飞书），直接用那一条（泡泡 #89 #90）
  const quoteMedia = useMemo(() => {
    const out = new Map<string, { thumb?: Attachment; count: number; exact?: boolean }>();
    const messages = items.map((i) => i.message);
    for (const m of messages) {
      const q = m.msg_type === "text" ? parseQuote(m.content) : null;
      if (!q) continue;
      if (m.quoted_id) {
        const att = m.quoted_attachment;
        if (att) out.set(m.id, { thumb: isImage(att) ? att : undefined, count: 1, exact: true });
        continue;
      }
      if (!quotedMediaKind(q.quoted)) continue;
      const found = findQuotedMedia(messages, { who: q.who ?? quoteWho.get(m.id) ?? null, quoted: q.quoted }, m.sent_at);
      const att = found.length === 1 ? found[0].attachment : undefined;
      out.set(m.id, { thumb: att && isImage(att) ? att : undefined, count: found.length });
    }
    return out;
  }, [items, quoteWho]);
  // 这个群聊天记录里的全部图片（含正在发的），看大图时可以左右切换
  const chatImages = useMemo(
    () =>
      [
        ...items
          .filter((i) => !sentCopies.hidden.has(i.message.id))
          .flatMap((i) => [i.message.attachment, ...(i.message.record?.items ?? []).map((r) => r.attachment as Attachment | undefined)]),
        ...(moreAfter ? [] : sentCopies.bubbles.flatMap((t) => t.attachments)),
      ].filter((a): a is Attachment => !!a && isImage(a)),
    [items, sentCopies, moreAfter],
  );
  const focus =
    [...open, ...awaiting].find((i) => i.suggestion!.id === focusId) ??
    open[open.length - 1] ??
    awaiting[awaiting.length - 1] ??
    null;
  const shownIndex = focus ? open.indexOf(focus) : 0;
  // 一条建议可能回同一轮的好几条客户消息（连发、几个人各说一句），这几条一起高亮
  const sugById = useMemo(
    () => new Map(items.flatMap((i) => (i.suggestion ? [[i.suggestion.id, i.suggestion] as const] : []))),
    [items],
  );
  const focusRound = useMemo(() => {
    if (!focus) return [];
    const ids = focus.suggestion?.covers?.length ? focus.suggestion.covers : [focus.message.id];
    const found = ids.map((id) => items.find((i) => i.message.id === id)?.message).filter((m): m is Message => !!m);
    return found.length ? found : [focus.message];
  }, [focus, items]);
  const roundIds = useMemo(() => new Set(focusRound.map((m) => m.id)), [focusRound]);

  const shown = groups.filter((g) => (view !== "starred" || g.starred) &&
    (!search.trim() || groupLabel(g.group_name, g.group_id).includes(search.trim())));
  // 没打开的群里有打了一半没发的字：和企业微信一样在列表里标「[草稿]」（每次刷新列表时读一遍，很快）
  const drafts = allDrafts();
  const current = target ? groups.find((g) => sameGroup(target, g)) : undefined;
  const groupName =
    current?.group_name ?? [...items].reverse().find((i) => i.message.group_name)?.message.group_name ?? null;
  const singleChat = current?.single ?? single;
  // 能 @ 群成员的渠道（和输入框里的 @ 一样）：企业微信、飞书、钉钉、泡泡的群聊
  const canAt = !singleChat && (target?.channel === "wecom" || target?.channel === "feishu" || target?.channel === "dingtalk" || target?.channel === "popo");

  // 还没处理完的：没回复的客户消息、没发出去的回复。群列表里的数是全群的，聊天里只算已加载的
  const unsent = outbox.filter((t) => t.status === "failed" || t.status === "cancelled").length;
  const openCount = Math.max(current ? current.pending_count : 0, open.length + unsent);
  const handling = who.handlers.some((h) => h.id === me.id);
  const meAssist = who.handlers.some((h) => h.id === me.id && h.assist);
  // 几个人一起处理时，结束只结束我这一份；协助的人结束只是自己退出，负责的人都结束了整个会话才结束
  const endMine = who.open && handling && (meAssist || who.handlers.filter((h) => !h.assist).length > 1);
  const canTransfer = who.open && (admin || handling || who.owner?.id === me.id);
  // 群里该有人处理、现在没人的组可以拉进来（如 BI 运维、某组自己结束了又要找他们）；那个组的人自己点就是「我也来处理」
  const mySide = mySideOf(me, who.handlers);
  const inviteTeams = missingTeams(who.teams, who.handlers, who.open).flatMap((team) => {
    const self = me.team?.id === team.id && !handling;
    return canTransfer || self ? [{ team, self }] : [];
  });
  // 两边都要的轮次，对方处理过了、我这边还没回的（最新的在后）
  const sideWaits = useMemo(
    () =>
      items.flatMap((i) => {
        const d = i.suggestion ? waitingOnMe(i.suggestion, mySide) : null;
        return d ? [{ item: i, done: d }] : [];
      }),
    [items, mySide],
  );
  // 管理员不接会话（只分配），要接用「转给同事」选自己。我那个组没人时用「我也来处理」，这里接的是同组那一份或最早那一份
  const takeFrom =
    who.handlers.find((h) => h.team_id && h.team_id === me.team?.id) ?? who.handlers.find((h) => !h.assist) ?? who.handlers[0];
  const canTake = who.open && !!takeFrom && !admin && !handling && !inviteTeams.some((t) => t.self);
  // 好几个人在处理、我不在其中：转之前先选转走谁的那一份（不选就按对方的组找同组那一份）
  const pickFrom = popMode === "transfer" && !handling && who.handlers.length > 1;
  // 请协助时不列管理员（不接会话、本来就能看所有群）和自己
  const assisting = popMode === "assist";
  const ranked = colleagues
    .filter((s) => s.active && s.role !== "developer" && !who.handlers.some((h) => h.id === s.id))
    .filter((s) => !assisting || (s.role !== "admin" && s.id !== me.id))
    .sort((a, b) => Number(b.online) - Number(a.online) || a.open_count - b.open_count);
  const shownPeople = transferQ.trim() ? ranked.filter((s) => matchStaff(s, transferQ)) : ranked;

  // 会话结束的分隔线放在结束前的最后一条消息后面；落在已加载范围之外的不显示
  const endsAt = useMemo(() => {
    const before: Mark[] = [];
    const after = new Map<number, Mark[]>();
    if (!items.length) return { before, after };
    const marks: Mark[] = [
      ...ends.map((e) => ({ id: e.id, at: e.ended_at, end: e })),
      ...starts.map((s) => ({ id: `start-${s.id}`, at: s.started_at, start: s })),
      ...takes.map((t) => ({ id: `take-${t.id}`, at: t.at, take: t })),
      ...joins.map((j) => ({ id: `join-${j.id}`, at: j.at, join: j })),
    ].sort((a, b) => ms(a.at) - ms(b.at));
    for (const e of marks) {
      const t = ms(e.at);
      if (t < ms(items[0].message.sent_at)) {
        if (!moreBefore) before.push(e);
        continue;
      }
      let i = items.length - 1;
      while (i > 0 && ms(items[i].message.sent_at) > t) i--;
      if (i === items.length - 1 && moreAfter) continue;
      after.set(i, [...(after.get(i) ?? []), e]);
    }
    return { before, after };
  }, [ends, starts, takes, joins, items, moreBefore, moreAfter]);

  return (
    <div className={`chat-layout ${target && cardOpen ? "with-card" : ""}`}>
      <div className={`group-list ${target ? "has-target" : ""}`}>
        <div className="tabs group-tabs">
          {VIEWS.filter((v) => admin || !v.admin).map((v) => (
            <button
              key={v.key}
              aria-pressed={view === v.key}
              className={view === v.key ? "on" : ""}
              onClick={() => setView(v.key)}
            >
              {admin ? v.label : (v.mine ?? v.label)}
            </button>
          ))}
        </div>
        {remind.length > 0 && (
          <div className="remind-bar">
            <div className="remind-body">
              <span>{remind.length > 1 ? `有 ${remind.length} 个群` : "这个群"}分给了你，还在等回复：</span>
              {remind.slice(0, REMIND_NAMES).map((g) => (
                <button
                  key={groupKey(g)}
                  className="link remind-name"
                  title={`打开「${groupLabel(g.group_name, g.group_id)}」`}
                  onClick={() => !sameGroup(target, g) && setTarget({ channel: g.channel, group_id: g.group_id })}
                >
                  {groupLabel(g.group_name, g.group_id)}
                </button>
              ))}
              {remind.length > REMIND_NAMES && <span>还有 {remind.length - REMIND_NAMES} 个，看下面带红数字的</span>}
            </div>
            <button className="link" aria-label="知道了" onClick={() => setRemind([])}>知道了</button>
          </div>
        )}
        <div className="group-search-row">
          <input className="group-search" placeholder="搜索群名" value={search} onChange={(e) => setSearch(e.target.value)} />
          <button
            className="start-btn"
            title="主动给一个群发消息：选群后发出第一条，就开始一个新会话，由你跟进"
            onClick={() => setPicking(true)}
          >
            <MessageSquarePlus size={15} aria-hidden />
            发起会话
          </button>
        </div>
        {error && !target && <p className="error pad">加载失败：{error}</p>}
        {shown.length === 0 && !loadingGroups && !error && !moreGroups && (
          <p className="empty pad">
            {view === "starred" ? (search.trim() ? "特别关注中没有匹配的会话" : "点会话旁的星标，加入特别关注") : view === "todo"
              ? "没有待处理的群 🎉"
              : view === "unassigned"
                ? "没有等着分配的会话"
                : admin
                  ? "暂无群聊"
                  : "还没有分给你的群"}
          </p>
        )}
        <ul>
          {shown.map((g) => {
            const k = groupKey(g);
            const draftText = sameGroup(target, g) ? undefined : drafts.get(k);
            const left = g.pending_count;
            // 管理员看谁在处理；其他人只在替别人处理时标出来
            // 没有进行中的会话：标「已结束」，免得以为结束不了
            const endedChip =
              !g.conversation_open && left === 0 && g.ended_at ? (
                <span className="who-chip ended" title={`${g.ended_by ? `${g.ended_by} ` : ""}${endTime(g.ended_at)} 结束了会话`}>
                  已结束
                </span>
              ) : null;
            const hs = g.conversation_open ? g.handlers : [];
            const mine = hs.find((h) => h.id === me.id);
            const chip = admin
              ? g.conversation_open
                ? hs.length
                  ? (
                    <span className="who-chip" title={[handlersTip(hs), g.started_by ? `${g.started_by} 主动发起的会话` : ""].filter(Boolean).join("\n")}>
                      {hs.length > 2 ? `${handlerName(hs[0])}等${hs.length}人` : hs.map(handlerName).join("、")}
                    </span>
                  )
                  : <span className="who-chip warn">待分配</span>
                : endedChip
              // 和谁一起处理不在列表里标，点开会话顶上有（泡泡 #63 曹俊：列表太挤）
              : mine && g.started_by === me.name
                ? <span className="who-chip started" title="你主动发起的会话，客户回复也先到你这里">我发起</span>
                : mine && insteadOf(mine, me)
                  ? <span className="who-chip" title={`${mine.team_name ?? "本组"}在这个群的负责人是 ${insteadOf(mine, me)?.name}，现在由你处理`}>替{insteadOf(mine, me)?.name}</span>
                  : mine && left === 0
                    ? (
                      <span className="who-chip ended" title="客户的消息都处理完了，会话还没结束。问题解决了就点「结束」">
                        已回复
                      </span>
                    )
                    : endedChip;
            return (
              <li
                key={k}
                className={sameGroup(target, g) ? "on" : ""}
                onPointerEnter={() => {
                  window.clearTimeout(hoverTimer.current);
                  if (!sameGroup(target, g)) hoverTimer.current = window.setTimeout(() => prefetchConversation(me.id, g), PREFETCH_HOVER_MS);
                }}
                onPointerLeave={() => window.clearTimeout(hoverTimer.current)}
                onPointerDown={() => !sameGroup(target, g) && prefetchConversation(me.id, g)}
                onClick={() => !sameGroup(target, g) && setTarget({ channel: g.channel, group_id: g.group_id })}
              >
                <span className={`g-avatar ${g.channel}`} aria-hidden>
                  {(g.group_name ?? "群").trim().slice(0, 1)}
                </span>
                <div className="g-main">
                  <div className="g-top">
                    <span className={`g-name ${g.group_name ? "" : "unnamed"}`}>{groupLabel(g.group_name, g.group_id)}</span>
                    {chip}
                    <time>{shortTime(g.last_message_at)}</time>
                    {(left > 0 || g.conversation_open) && (
                      <button
                        className="g-end"
                        title={mine && hs.length > 1 ? "结束我这一份，别的组照常处理" : "结束会话"}
                        disabled={busy}
                        onClick={(e) => {
                          e.stopPropagation();
                          endGroup(g);
                        }}
                      >
                        结束
                      </button>
                    )}
                  </div>
                  <div className="g-bottom">
                    {/* 列表只标少见的：企业微信、客户群占绝大多数，不再每行都标（泡泡 #63 曹俊：列表太挤，点开会话顶上都有） */}
                    {g.channel !== "wecom" && <span className={`tag ${g.channel}`}>{CHANNEL_LABEL[g.channel]}</span>}
                    {g.single && <span className="ext single" title={singleTip(g.single)}>单聊</span>}
                    {view === "todo" && g.unread_transfer && <span className="g-transfer-unread">新转入 · 未读</span>}
                    {draftText ? (
                      <span className="g-preview" title={`没发出去的草稿：${draftText}`}>
                        <b className="g-draft">[草稿]</b> {draftText}
                      </span>
                    ) : (
                      <span className="g-preview">{g.last_content}</span>
                    )}
                    <button type="button" className="g-star" aria-pressed={!!g.starred}
                      aria-label={`${g.starred ? "取消特别关注" : "加入特别关注"} ${groupLabel(g.group_name, g.group_id)}`}
                      title={g.starred ? "取消特别关注" : "加入特别关注"}
                      disabled={starBusy.has(k)}
                      onPointerEnter={() => window.clearTimeout(hoverTimer.current)}
                      onPointerDown={(e) => e.stopPropagation()}
                      onClick={(e) => { e.stopPropagation(); void toggleStar(g); }}>
                      <Star size={16} fill={g.starred ? "currentColor" : "none"} aria-hidden />
                    </button>
                    {g.pending_count > 0 && (
                      <span className="g-badge" title="客户发来、我方还没回的消息条数，我方在群里一回话就清零（没发出去的回复也算在里面）">
                        {g.pending_count}
                      </span>
                    )}
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
        {moreGroups && <button type="button" className="link g-more" disabled={loadingGroups}
          onClick={() => loadGroups(true)}>{loadingGroups ? "加载中…" : "加载更多会话"}</button>}
      </div>
      <section className="chat-pane">
        {!target && <p className="empty pad">在左边选一个群，查看聊天记录并回复</p>}
        {target && (
          <>
            <div className="chat-head">
              <button className="link back" onClick={() => setTarget(null)}>‹ 群列表</button>
              {nameDraft === null ? (
                <>
                  <b className={groupName ? "" : "unnamed"}>{groupName ?? "未命名的群"}</b>
                  {/* 飞书、钉钉的群名由工作台自动取，改名也会跟着变；企业微信的发送电脑靠群名找群，要和客户端里一字不差；
                      泡泡的群名也自动查，查不到时照泡泡里的填。单聊的名字跟着渠道变，不在这里改 */}
                  {singleChat && (
                    <span className="ext single" title={singleTip(singleChat)}>
                      单聊 · {singleChat.account_name}
                    </span>
                  )}
                  {!singleChat && ((target.channel !== "feishu" && target.channel !== "dingtalk") || !groupName) && (
                    <button
                      className="link name-btn"
                      title={
                        target.channel === "wecom"
                          ? "照企业微信里显示的群名填写，自动发送靠它找群"
                          : target.channel === "popo"
                            ? "照泡泡里显示的群名填，按群名分给哪个组也看它"
                            : `${CHANNEL_LABEL[target.channel]}没给群名时，填一个方便在工作台里认出来`
                      }
                      onClick={() => setNameDraft(groupName ?? "")}
                    >
                      {groupName ? "改群名" : "填写群名"}
                    </button>
                  )}
                </>
              ) : (
                <form
                  className="name-edit"
                  onSubmit={(e) => {
                    e.preventDefault();
                    saveName();
                  }}
                >
                  <input
                    autoFocus
                    value={nameDraft}
                    maxLength={256}
                    placeholder={target.channel === "wecom" ? "和企业微信里显示的群名一字不差" : "在工作台里显示的群名"}
                    onChange={(e) => setNameDraft(e.target.value)}
                    onKeyDown={(e) => e.key === "Escape" && setNameDraft(null)}
                  />
                  <button type="submit" className="primary" disabled={busy || !nameDraft.trim()}>保存</button>
                  <button type="button" className="link" onClick={() => setNameDraft(null)}>取消</button>
                </form>
              )}
              <span className={`tag ${target.channel}`}>{CHANNEL_LABEL[target.channel]}</span>
              {current && <span className="msg-count">共 {current.message_count} 条消息</span>}
              {!cardOpen && (
                <button
                  className={`cust-chip ${unlinked ? "unset" : ""}`}
                  title={unlinked ? "还没对上客户，打开客户档案选一家" : "打开客户档案"}
                  onClick={() => setCardOpen(true)}
                >
                  {card?.profile?.name ?? card?.link.customer ?? (unlinked ? "还没对上客户，去选" : "客户档案")}
                  {card?.profile?.level && card.profile.level !== "普通" && <span className="lvl imp">{card.profile.level}</span>}
                  {card && card.alerts.length > 0 && <span className="cust-dot" title={card.alerts.join("；")} />}
                </button>
              )}
              <WhoChip who={who} me={me} lastEnd={openCount === 0 ? ends[ends.length - 1] : undefined} />
              <div className="head-actions" ref={transferBox}>
                <ChatSearch
                  key={groupKey(target)}
                  channel={target.channel}
                  groupId={target.group_id}
                  onJump={jumpTo}
                  onOpen={() => setTransferOpen(false)}
                />
                {canTake && (
                  <button
                    disabled={busy}
                    title={`从${takeFrom?.name ?? "别人"}手里接过${who.handlers.length > 1 ? "那一份" : "这次会话"}，对方会收到提醒`}
                    onClick={takeOver}
                  >
                    我来接
                  </button>
                )}
                {inviteTeams.map(({ team, self }) => (
                  <button
                    key={team.id}
                    disabled={busy}
                    title={
                      self
                        ? `加入这个会话，负责${team.name}这一份${who.handlers.length ? `，和${who.handlers.map(handlerName).join("、")}一起` : ""}`
                        : `给${team.name}分一个人：这个群${team.name}的负责人在线就拉他，不在线拉同组在线的人；已经在处理的人照常处理`
                    }
                    onClick={() => invite(team, self)}
                  >
                    {self ? "我也来处理" : inviteTeams.length > 1 ? `拉${team.name}` : `拉${team.name}一起处理`}
                  </button>
                ))}
                {canTransfer && who.handlers.length > 0 && (
                  <button
                    disabled={busy}
                    aria-expanded={transferOpen && assisting}
                    title="点名请一位同事进来一起看（不限组），你照常处理；对方能看能回，点结束只是对方自己退出"
                    onClick={() => (transferOpen && assisting ? setTransferOpen(false) : openTransfer("assist"))}
                  >
                    请同事协助
                  </button>
                )}
                {canTransfer && (
                  <button
                    disabled={busy}
                    aria-expanded={transferOpen && !assisting}
                    onClick={() => (transferOpen && !assisting ? setTransferOpen(false) : openTransfer())}
                  >
                    {who.handlers.length ? "转给同事" : "分给…"}
                  </button>
                )}
                <button
                  disabled={busy}
                  title="客户的问题当场解决不了：AI 把这一轮聊天整理成工单，有人负责、有时限跟进"
                  onClick={() =>
                    openTicketDialog("conversation", target, {
                      suggestionId: focus?.suggestion?.id ?? null,
                      messageIds: focus ? focusRound.map((m) => m.id) : [],
                    })
                  }
                >
                  转工单
                </button>
                {upgradeAccess?.allowed && upgradeAccess.group_ok && (
                  <button
                    disabled={busy}
                    title="客户要升级有数BI：带出客户、环境、版本和客户原话，补几项后交给 BI 运维审批排期"
                    onClick={() => setUpgradeAsk({ target, messageIds: focus ? focusRound.map((m) => m.id) : [] })}
                  >
                    提交升级
                  </button>
                )}
                <button
                  disabled={busy || (openCount === 0 && !who.open)}
                  title={
                    endMine
                      ? "只结束你这一份，别的组照常处理；客户再发消息，你们组会重新分人"
                      : openCount || who.open
                        ? `结束这个会话${unsent > 0 ? `（没发出去的 ${unsent} 条回复不再发送）` : ""}；客户再发消息会重新回到待处理`
                        : "没有进行中的会话"
                  }
                  onClick={() => endGroup(target)}
                >
                  {endMine ? "结束我这份" : "结束会话"}
                </button>
                {transferOpen && (
                  <div className="transfer-pop" role="dialog" aria-label={assisting ? "请同事协助" : "转给同事"}>
                    <p className="hint">
                      {assisting
                        ? "选一位同事进来一起看，你照常处理。对方会收到提醒，能看到这个群、能帮着回；对方点结束只是自己退出。"
                        : !who.handlers.length
                        ? "这次会话还没分给人，选一个人处理。"
                        : handling && who.handlers.length > 1
                          ? "转出后由对方接手你这一份，别的组照常处理。还没回复的消息会记为 AI 没答上。"
                          : pickFrom
                            ? "好几个人在处理：先选转走谁的那一份；不选就转走和接手同事同一组的那一份。"
                            : "转出后由对方处理，这个群会出现在对方的待处理里。还没回复的消息会记为 AI 没答上。"}
                    </p>
                    {pickFrom && (
                      <div className="transfer-from" role="radiogroup" aria-label="转走谁的那一份">
                        {who.handlers.map((h) => (
                          <button
                            key={h.id}
                            type="button"
                            role="radio"
                            aria-checked={transferFrom === h.id}
                            className={transferFrom === h.id ? "on" : ""}
                            title={h.team_name ? `${h.name} · ${h.team_name}` : h.name}
                            onClick={() => setTransferFrom(transferFrom === h.id ? null : h.id)}
                          >
                            {handlerName(h)}
                            {h.team_name && <small>{h.team_name}</small>}
                          </button>
                        ))}
                      </div>
                    )}
                    {ranked.length > 0 && (
                      <input
                        className="transfer-search"
                        type="search"
                        autoFocus
                        placeholder="搜名字、拼音或组名"
                        aria-label="搜同事"
                        value={transferQ}
                        onChange={(e) => setTransferQ(e.target.value)}
                        onKeyDown={(e) => {
                          // 只剩一个人时回车直接转；好几个人时不猜，免得转错
                          if (e.key === "Enter" && !e.nativeEvent.isComposing && shownPeople.length === 1 && !busy) {
                            e.preventDefault();
                            (assisting ? askAssist : transfer)(shownPeople[0]);
                          }
                        }}
                      />
                    )}
                    {ranked.length === 0 && (
                      <p className="hint">{colleagues.length ? (assisting ? "没有可以请的同事" : "没有可以转的同事") : "加载中…"}</p>
                    )}
                    {ranked.length > 0 && shownPeople.length === 0 && <p className="hint">没有找到「{transferQ.trim()}」</p>}
                    <ul className="people">
                      {shownPeople.map((s) => (
                        <li key={s.id}>
                          <button disabled={busy} onClick={() => (assisting ? askAssist(s) : transfer(s))}>
                            <span className="ava s">
                              {s.name.slice(0, 1)}
                              <i className={`st-dot ${s.online ? "online" : s.status === "away" ? "away" : "off"}`} />
                            </span>
                            <span className="nm">
                              {s.name}
                              {s.id === me.id && <small>（我）</small>}
                            </span>
                            {s.team && <span className="team-tag">{s.team.name}</span>}
                            {s.on_duty && <span className="duty-tag" title="今天在值班排班上">今天值班</span>}
                            <span className="meta">
                              {s.online ? "在线" : s.status === "away" ? "离开" : "不在线"} · 手上 {s.open_count} 个
                            </span>
                          </button>
                        </li>
                      ))}
                    </ul>
                  </div>
                )}
              </div>
            </div>
            {groupUpgrades.length > 0 && (
              <div className="tk-banner">
                <span>这个群的升级：</span>
                {groupUpgrades.map((u) => (
                  <button key={u.id} className="ug-line" title="打开升级申请" onClick={() => openUpgrade(u)}>
                    <span className="ug-line-ver">
                      有数BI {u.current_version || "?"} → {u.target_version || "?"}
                      {u.plan_start && ["已排期", "执行中"].includes(u.stage) ? ` · ${planWindow(u.plan_start, u.plan_end)}` : ""}
                    </span>
                    <StageChip stage={u.stage} label={u.stage === "待审批" ? "待运维审批" : undefined} />
                  </button>
                ))}
              </div>
            )}
            {groupTickets.length > 0 && (
              <div className="tk-banner">
                <span>这个群有 {groupTickets.length} 张没结的工单：</span>
                {groupTickets.map((t) => (
                  <TicketLine key={t.id} t={t} onOpen={() => onOpenTicket?.(t.id)} />
                ))}
              </div>
            )}
            <ImageGallery images={chatImages}>
              <div
                className="chat-list"
                ref={listRef}
                onScroll={(e) => {
                  const el = e.currentTarget;
                  const gap = el.scrollHeight - el.scrollTop - el.clientHeight;
                  stick.current = gap < 60;
                  // 翻上去超过一屏的三分之一才出「回到最新」，回到底部就收起、新消息数清零
                  const up = gap > Math.max(200, el.clientHeight / 3);
                  setAway(up);
                  const last = items[items.length - 1]?.message.id ?? null;
                  setSeenId((prev) => (gap < 60 ? null : (prev ?? last)));
                }}
                onLoadCapture={() => {
                  const el = listRef.current;
                  if (el && stick.current) el.scrollTop = el.scrollHeight;
                }}
              >
                {error && <p className="error">加载失败：{error}</p>}
                {loading && <p className="empty pad">加载中…</p>}
                {moreBefore && <button className="load-more" onClick={loadOlder}>加载更早的消息</button>}
                {!loading && !moreBefore && items.length > 0 && <p className="chat-start">已经是最早的消息</p>}
                {!loading && !error && items.length === 0 && singleChat && (
                  <p className="chat-start fresh-friend">
                    还没和「{groupName ?? singleChat.contact_name}」在工作台聊过。在下面写好第一句发出，会用企业微信「
                    {singleChat.account_name}」发给对方，发出后一两分钟这里就能看到。
                  </p>
                )}
                {endsAt.before.map((e) => (
                  <MarkSep key={e.id} mark={e} />
                ))}
                {items.map(({ message: m, suggestion }, i) => (
                  <div key={m.id}>
                    {(i === 0 || day(items[i - 1].message.sent_at) !== day(m.sent_at)) && (
                      <div className="day-sep">{day(m.sent_at)}</div>
                    )}
                    {!sentCopies.hidden.has(m.id) && !popoParts.hidden.has(m.id) && (
                      <div
                        id={`m-${m.id}`}
                        className={`bubble-row ${m.from_customer ? "cust" : isMine(m) ? "staff mine" : m.our_account ? "staff acct" : "staff"} ${roundIds.has(m.id) ? "focused" : ""} ${m.recalled_at ? "recalled" : ""}`}
                      >
                        {(() => {
                          // 群聊里点头像 @ 他；单聊只有对方一个人，不用 @。工作台自己发的、名单里没有的人（发送号自己、已退群）点不了
                          if (!canAt) return <Avatar name={m.sender_name} customer={m.from_customer} />;
                          const ours = sentCopies.under.has(m.id);
                          const ok = !ours && (atIds ? atIds.has(m.sender_id) : !!m.sender_name);
                          if (!ok) {
                            return (
                              <Avatar
                                name={m.sender_name}
                                customer={m.from_customer}
                                title={ours ? undefined : `群成员名单里没有「${senderName(m)}」，@ 不了（可能已退群，或是工作台自己的发送号）`}
                              />
                            );
                          }
                          return (
                            <Avatar
                              name={m.sender_name}
                              customer={m.from_customer}
                              onAt={() => atMessage(m)}
                              title={`点头像 @ ${senderName(m)}，发出后对方会收到 @ 提醒`}
                            />
                          );
                        })()}
                        <div className="msg-col">
                          <SenderLine
                            name={senderName(m)}
                            kind={m.sender_kind}
                            at={m.sent_at}
                            colleague={isColleague(m)}
                            account={m.our_account && !isMine(m) ? otherAccount(m.account_team) : undefined}
                            onTag={admin && m.sender_kind !== "internal" ? () => setMateAsk(mateAsk === m.id ? null : m.id) : undefined}
                            tagHint={isColleague(m) ? "点一下可以改回按客户处理" : "是我们的同事？点一下标成同事"}
                          >
                            {admin && needsRealName(m) && (
                              <button
                                type="button"
                                className="name-fill-btn"
                                title={`${CHANNEL_LABEL[m.channel]}没给这个人的真名，点一下填上`}
                                onClick={() => setNameAsk(nameAsk === m.id ? null : m.id)}
                              >
                                填真名
                              </button>
                            )}
                            {canAutoSend(target.channel) && !m.recalled_at && (
                              <button
                                type="button"
                                className="quote-btn"
                                title={`引用这条消息回复，发到群里会显示成${CHANNEL_LABEL[target.channel]}的引用`}
                                onClick={() => quoteMessage(m, suggestion)}
                              >
                                <MessageSquareQuote aria-hidden strokeWidth={2} />
                                引用
                              </button>
                            )}
                          </SenderLine>
                          {nameAsk === m.id && (
                            <NameFill
                              channel={m.channel}
                              masked={m.sender_name || m.sender_id.split("@")[0]}
                              busy={busy}
                              onSave={(name) => fillName(m, name)}
                              onCancel={() => setNameAsk(null)}
                            />
                          )}
                          {mateAsk === m.id && (
                            <div className="mate-ask" role="dialog" aria-label={isColleague(m) ? "改回按客户处理" : "标成同事"}>
                              <p>
                                {isColleague(m)
                                  ? `「${senderName(m)}」不是同事、是客户？之后他在所有群里说的话都按客户处理、生成 AI 建议。`
                                  : `「${senderName(m)}」是我们的同事？标成同事后，他在所有群里说的话都不生成 AI 建议、算作我方回复，还没处理的建议一起收起。`}
                              </p>
                              <div className="mate-actions">
                                <button className="primary" disabled={busy} onClick={() => markMate(m, !isColleague(m))}>
                                  {isColleague(m) ? "不是同事，按客户处理" : "是同事"}
                                </button>
                                <button disabled={busy} onClick={() => setMateAsk(null)}>取消</button>
                              </div>
                            </div>
                          )}
                          {m.recalled_at && (
                            <span className="recalled-tag" title={`${hm(m.recalled_at)} 在群里撤回了，群里已经看不到这条`}>
                              已撤回
                            </span>
                          )}
                          <MessageBody
                            message={m}
                            parts={popoParts.parts.get(m.id)}
                            onChanged={() => refresh()}
                            quoteWho={quoteWho.get(m.id)}
                            quoteMedia={quoteMedia.get(m.id)}
                            onJumpQuote={(q) => jumpToQuoted(q, m)}
                          />
                          {!!m.reactions?.length && <Reactions list={m.reactions} />}
                          {(() => {
                            // 钉钉、飞书的真引用在聊天记录里只有回复的字：引用的是哪条按发送记录补上
                            const t = sentCopies.under.get(m.id);
                            if (!t?.quote || (m.msg_type === "text" && parseQuote(m.content))) return null;
                            return <QuoteRef who={t.quote.sender_name} text={t.quote.summary} />;
                          })()}
                          {suggestion?.status === "merged" && suggestion.fold_note &&
                          OPEN.includes(mergedTarget(suggestion, sugById)?.status ?? "merged") ? (
                            <FoldedChip
                              s={suggestion}
                              focused={!!focus && focus.suggestion?.id === mergedTarget(suggestion, sugById)?.id}
                              onFocus={() => {
                                const t = mergedTarget(suggestion, sugById);
                                if (t) setFocusId(t.id);
                              }}
                              onReopen={() => !busy && reopenOne(suggestion)}
                            />
                          ) : suggestion?.status === "merged" ? (
                            <MergedChip
                              target={mergedTarget(suggestion, sugById)}
                              focused={!!focus && roundIds.has(m.id)}
                              onFocus={() => {
                                const t = mergedTarget(suggestion, sugById);
                                if (t) setFocusId(t.id);
                              }}
                            />
                          ) : suggestion && (
                            <span className="chip-line">
                              <SugChip
                                s={suggestion}
                                focused={focus?.suggestion?.id === suggestion.id}
                                recalled={!!m.recalled_at}
                                onFocus={() => setFocusId(suggestion.id)}
                                onReopen={() => !busy && reopenOne(suggestion)}
                                onOpenTicket={onOpenTicket}
                              />
                              <DutyTag s={suggestion} compact />
                              {(() => {
                                const d = waitingOnMe(suggestion, mySide);
                                return d && mySide ? (
                                  <SideChip done={d} mySide={mySide} busy={busy} onSkip={() => skipSide(suggestion)} />
                                ) : null;
                              })()}
                            </span>
                          )}
                          {!sentCopies.under.has(m.id) && m.sent_by && (
                            // 撤回时限过了的（发件箱里早没有了）：仍写是谁用这个号在工作台发的
                            <div className="outbox-status sent-footer">
                              <span className="sent-by">由 {m.sent_by} 在工作台发出</span>
                            </div>
                          )}
                          {sentCopies.under.has(m.id) && (() => {
                            const t = sentCopies.under.get(m.id)!;
                            return (
                              <SentFooter
                                channel={target.channel}
                                task={t}
                                busy={busy}
                                canRecall={admin || (!!t.created_by && t.created_by === me.name)}
                                messageRecalled={!!m.recalled_at}
                                onAction={(k) => taskAction(t, k)}
                                onReedit={() => reedit(t)}
                                onEdit={(text) => editTask(t, text)}
                              />
                            );
                          })()}
                        </div>
                      </div>
                    )}
                    {endsAt.after.get(i)?.map((e) => (
                      <MarkSep key={e.id} mark={e} />
                    ))}
                  </div>
                ))}
                {moreAfter && <button className="load-more" onClick={loadNewer}>加载更新的消息</button>}
                {!moreAfter &&
                  sentCopies.bubbles.map((t) => (
                    <OutboxBubble
                      key={t.id}
                      channel={target.channel}
                      task={t}
                      busy={busy}
                      canRecall={admin || (!!t.created_by && t.created_by === me.name)}
                      mine={(!!t.created_by && t.created_by === me.name) || !!t.own_account}
                      onAction={(k, a) => taskAction(t, k, a)}
                      onReedit={() => reedit(t)}
                      onEdit={(text) => editTask(t, text)}
                    />
                  ))}
                {(away || moreAfter) && items.length > 0 && (() => {
                  // 翻上去以后来的消息条数（翻着的时候不会自动跳下去，这里提示一下）
                  const at = seenId ? items.findIndex((i) => i.message.id === seenId) : -1;
                  const fresh = at >= 0 ? items.length - 1 - at : 0;
                  return (
                    <div className="jump-latest">
                      <button
                        className={fresh > 0 ? "has-new" : ""}
                        title="回到最新的消息"
                        onClick={() => {
                          const el = listRef.current;
                          // 记录没加载到最新（从远处跳过来的）：重新打开这个群，显示最新的消息
                          if (moreAfter || !el) return target && setTarget({ ...target });
                          el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
                        }}
                      >
                        <ArrowDown size={14} aria-hidden />
                        {fresh > 0 ? `${fresh} 条新消息` : "回到最新"}
                      </button>
                    </div>
                  );
                })()}
              </div>
            </ImageGallery>
            {proposal && (
              <ReflowTip
                key={proposal.suggestion!.candidate!.id}
                item={proposal}
                onDone={() => {
                  refresh();
                  onKnowledgeChanged();
                }}
                onOpenKnowledge={onOpenKnowledge}
                notify={notify}
              />
            )}
            {sideWaits.length > 0 && mySide && (() => {
              const { item, done } = sideWaits[sideWaits.length - 1];
              const q = (item.suggestion?.question || item.message.content || "").replace(/\s+/g, " ").slice(0, 40);
              return (
                <div className="side-todo" role="status">
                  <b>{SIDE_LABEL[mySide]}这边还没回</b>
                  <span>
                    {doneText(done)}{q ? `：「${q}」` : ""}。这一轮两边都要处理，要补充{SIDE_LABEL[mySide]}的部分就直接在下面回。
                    {sideWaits.length > 1 && `（共 ${sideWaits.length} 轮）`}
                  </span>
                  <button
                    className="link"
                    onClick={() => document.getElementById(`m-${item.message.id}`)?.scrollIntoView({ block: "center", behavior: "smooth" })}
                  >
                    看是哪条
                  </button>
                  <button disabled={busy} onClick={() => skipSide(...sideWaits.map((w) => w.item.suggestion!))}>
                    {sideWaits.length > 1 ? `这 ${sideWaits.length} 轮都不用回` : "这边不用回"}
                  </button>
                </div>
              );
            })()}
            {!loading && !who.open && items.length > 0 && openCount === 0 && (
              <div className="start-tip">
                <MessageSquarePlus size={15} aria-hidden />
                <span>
                  {singleChat ? "这个单聊" : "这个群"}现在没有进行中的会话。直接在下面发消息，就会重新发起会话，由你跟进，客户回复也先到你这里。
                </span>
              </div>
            )}
            <Composer
              key={`${target.channel}:${target.group_id}`}
              active={active}
              confirmedView={loaded.current?.seq === openSeq.current && sameGroup(loaded.current.target, target)}
              channel={target.channel}
              groupId={target.group_id}
              groupName={groupName}
              single={singleChat}
              sendCheck={sendCheck}
              canAutoSend={canAutoSend(target.channel)}
              admin={admin}
              focus={focus}
              round={focusRound}
              focusIndex={shownIndex}
              openTotal={open.length}
              onFocusStep={(d) => {
                const next = open[shownIndex + d];
                if (next) {
                  setFocusId(next.suggestion!.id);
                  document.getElementById(`m-${next.message.id}`)?.scrollIntoView({ block: "center", behavior: "smooth" });
                }
              }}
              onChanged={changed}
              notify={notify}
              alerts={card?.alerts}
              inject={inject}
              onInjected={() => setInject(null)}
              onTicket={(source) =>
                focus &&
                openTicketDialog(source, target, {
                  suggestionId: focus.suggestion?.id ?? null,
                  messageIds: focusRound.map((m) => m.id),
                })
              }
              onOpenTicket={onOpenTicket}
              refill={refill}
              onRefilled={() => setRefill(null)}
              quoteReq={quoteReq}
              onQuoted={() => setQuoteReq(null)}
              atReq={atReq}
              onAtDone={() => setAtReq(null)}
              onMembers={setAtIds}
            />
          </>
        )}
      </section>
      {picking && (
        <StartPicker
          me={me}
          onClose={() => setPicking(false)}
          onPicked={(g) => {
            setPicking(false);
            setView("all");
            setSearch("");
            setTarget({ channel: g.channel, group_id: g.group_id });
            loadGroups();
          }}
          notify={notify}
        />
      )}
      {ticketAsk && (
        <TicketDialog
          me={me}
          source={ticketAsk.source}
          channel={ticketAsk.target.channel}
          groupId={ticketAsk.target.group_id}
          groupName={ticketAsk.groupName}
          suggestionId={ticketAsk.suggestionId}
          messageIds={ticketAsk.messageIds}
          notify={notify}
          onClose={() => setTicketAsk(null)}
          onOpenTicket={(id) => {
            setTicketAsk(null);
            onOpenTicket?.(id);
          }}
          onDone={(r) => ticketDone(ticketAsk, r)}
        />
      )}
      {upgradeAsk && (
        <UpgradeDialog
          channel={upgradeAsk.target.channel}
          groupId={upgradeAsk.target.group_id}
          messageIds={upgradeAsk.messageIds}
          editing={upgradeAsk.editing}
          onClose={() => setUpgradeAsk(null)}
          onDone={(u, all) => {
            const edited = !!upgradeAsk.editing;
            setUpgradeAsk(null);
            if (edited) upgradeChanged(u);
            else loadGroupUpgrades();
            notify(
              edited
                ? u.status === "pending"
                  ? "已重新提交给运维"
                  : "已保存"
                : `${upgradeCount(all)}已提交给${u.approver_name ?? "BI 运维"}审批，批了会通知你，进度挂在这个群顶上`,
            );
          }}
        />
      )}
      {upgradeOpen && !upgradeAsk && (
        <Modal title="升级申请" size="2xl" onClose={() => setUpgradeOpen(null)}>
          <UpgradeDetail
            u={upgradeOpen}
            inChat
            onChanged={upgradeChanged}
            onEdit={(u) => u.channel && setUpgradeAsk({ target: { channel: u.channel, group_id: u.group_id }, messageIds: [], editing: u })}
            onInsertReply={(text) => {
              setUpgradeOpen(null);
              setInject({ text, key: Date.now() });
              notify("给客户的通知已放进输入框，看过按发送就发出");
            }}
            notify={notify}
          />
        </Modal>
      )}
      {target && cardOpen && (
        <CustomerCard
          target={target}
          card={card}
          error={cardError}
          me={me}
          onClose={() => setCardOpen(false)}
          onChanged={loadCard}
          onEnvironment={active && cardFor.current === target ? onEnvironment : undefined}
          notify={notify}
        />
      )}
    </div>
  );
}

const reactionGlyph = emojiGlyph;

/** 群里有人对这条消息点的表情回应（钉钉），像钉钉里一样挂在消息下面：「👌 张莹」。只显示，不算客户回复、不影响待回复 */
function Reactions({ list }: { list: Reaction[] }) {
  return (
    <div className="reactions">
      {list.map((r) => {
        const top = r.users.slice(0, 3);
        const who = r.count > top.length ? (top.length ? `${top.join("、")} 等 ${r.count} 人` : `${r.count} 人`) : top.join("、");
        return (
          <span
            key={r.emoji}
            className="reaction"
            title={`${r.users.join("、") || `${r.count} 人`}${r.count > r.users.length && r.users.length ? ` 等 ${r.count} 人` : ""}在群里点了「${r.emoji}」（只是表情回应，不算回复）`}
          >
            {(() => {
              const glyph = reactionGlyph(r.emoji);
              return glyph ? <span className="reaction-emoji">{glyph}</span> : <span className="reaction-name">{r.emoji}</span>;
            })()}
            {who}
          </span>
        );
      })}
    </div>
  );
}
