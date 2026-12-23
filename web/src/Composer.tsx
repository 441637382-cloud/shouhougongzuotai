import { useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from "react";
import {
  adopt,
  attachFromUrl,
  CHANNEL_LABEL,
  SEND_HELP,
  attachmentUrl,
  dismiss,
  waive,
  fetchMembers,
  PRODUCT_CODES,
  PRODUCT_LABEL,
  productLabel,
  regenerate,
  ConfirmAgentError,
  fetchSendRoute,
  reasonOf,
  sendToGroup,
  setSendRoute,
  setSuggestionProduct,
  setUnusedReason,
  UNUSED_REASON_LABEL,
  uploadAttachment,
  type Attachment,
  type InboxItem,
  type Member,
  type DocImage,
  type ProductCode,
  type QuoteBrief,
  type SendRoute,
  type SingleChat,
  type Suggestion,
  type UnusedReason,
} from "./api";
import { ACK_TEXT, replyKindOf } from "./replyKind";
import AiChat from "./AiChat";
import CopyButton, { copyText } from "./CopyButton";
import { clipboardFiles, isEditable } from "./clipboard";
import Knowledge, { knowledgeBasis } from "./Knowledge";
import { useImageViewer } from "./ImageViewer";
import { FileIcon, formatSize, isImage } from "./MessageBody";
import { sizeProblem } from "./fileLimits";
import { senderName } from "./Sender";
import { ownText as ownWords } from "./quoteText";
import { DutyTag } from "./Duty";
import { usePhone } from "./phone";
import {
  MentionBackdrop,
  MentionMenu,
  activeQuery,
  filterMembers,
  findMentions,
  memberOf,
  toRefs,
  type Picked,
} from "./Mentions";
import { MOD, SEND_KEYS, loadSendKey, saveSendKey, type SendKey } from "./sendKey";
import { clearDraft, loadDraft, saveDraft } from "./draft";

const CONFIDENCE: Record<string, string> = { high: "把握高", medium: "把握一般", low: "把握低" };
const LEVEL: Record<string, number> = { high: 3, medium: 2, low: 1 };

type Verdict = { tone: "ok" | "mid" | "warn" | "idle"; label: string; title: string };

/** 建议卡第二块：这条建议能不能直接用，一句话说清楚（AI 的理由收进「详情」） */
function verdictOf(s: Suggestion, maybeNoReply: boolean, grounded: boolean): Verdict {
  if (maybeNoReply)
    return { tone: "idle", label: "可能不用回复", title: "AI 判断这一轮客户只是确认、致谢之类，可能不用回复；确认后点「无需回复」" };
  if (!s.can_answer)
    return { tone: "warn", label: "仅供参考", title: "AI 判断自己答不了，这条只是个开头，需要你补充或改写后再发" };
  if (s.confidence === "high" && grounded)
    return { tone: "ok", label: "可直接用", title: "AI 有把握，看一眼没问题就可以采纳发出" };
  if (s.confidence === "high")
    return { tone: "mid", label: "核对后可用", title: "AI 觉得有把握，但知识库里没有依据，发之前核对一下内容" };
  if (s.confidence === "low")
    return { tone: "warn", label: "仅供参考", title: "AI 把握低，发之前请核对内容，必要时点「修改」" };
  return { tone: "mid", label: "核对后可用", title: "AI 觉得能答，但把握一般，发之前核对一下内容" };
}

/** 建议卡按哪种状态显示：先接住、等正式答复的，这一轮本身已算回过，卡片按 AI 写没写好来显示 */
function cardStatus(s: Suggestion): Suggestion["status"] {
  if (!s.awaiting_answer) return s.status;
  return s.content ? "ready" : s.error ? "failed" : "generating";
}

/** AI 写一条建议一般要 20–40 秒（12 月线上：一半在 25 秒内，九成在 45 秒内） */
function GeneratingHint({ s }: { s: Suggestion }) {
  // 先接住的那条状态已经变了，按建议创建的时间算；平常按开始生成（状态改成生成中）的时间算
  const since = s.awaiting_answer ? s.created_at : s.updated_at;
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const t = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(t);
  }, []);
  const secs = since ? Math.max(0, Math.round((now - new Date(since).getTime()) / 1000)) : null;
  if (secs === null || secs > 600) return <span className="sug-state pending">AI 正在写建议</span>;
  return (
    <span className="sug-state pending" title="AI 一般 20–40 秒写好。客户在等的话可以先回一句接住，建议写好后照样能用">
      AI 正在写建议 · 已 {secs} 秒{secs > 60 ? "，比平时慢" : ""}
    </span>
  );
}

// 「等不及」后台按 AI 有没有写好自动认，这里不问
const WHY: UnusedReason[] = ["wrong", "long", "context", "promise", "style", "other"];

/** 已先接住、等正式答复：先回的那句是什么、谁回的 */
function AckTag({ s }: { s: Suggestion }) {
  return (
    <span
      className="verdict idle ack-tag"
      title={`${s.acked_by ?? "我方"}已先回「${s.ack_content ?? ""}」。正式答复用 AI 建议或自己写都行，发出后记在这一轮`}
    >
      已接住 · 待正式答复
    </span>
  );
}

// 「详情」展开还是收起，记在各人自己的浏览器里
const DETAIL_KEY = "ai-detail-open";
function loadDetailOpen(): boolean {
  try {
    return localStorage.getItem(DETAIL_KEY) === "1";
  } catch {
    return false;
  }
}
/**
 * 建议卡收起成一行还是展开。按两类记：把握高（可直接用、核对后可用）和把握低（仅供参考、可能不用回复），
 * 宽屏和矮窗口（笔记本）各记各的，存在各人自己的浏览器里。
 * 没点过时：宽屏上把握高的展开、把握低的收起；矮窗口一律先收起。
 */
const CARD_KEY = "ai-card-open";
// 放大的建议卡给聊天记录至少留这么高（约两三条消息），还看得到客户最后说了什么
const CHAT_KEEP = 140;
const SHORT_WINDOW = "(max-height: 879px)";
type CardPrefs = Record<string, boolean>;
function loadCardPrefs(): CardPrefs {
  try {
    const v: unknown = JSON.parse(localStorage.getItem(CARD_KEY) ?? "{}");
    return v && typeof v === "object" ? (v as CardPrefs) : {};
  } catch {
    return {};
  }
}
function useShortWindow(): boolean {
  const query = () => (typeof window.matchMedia === "function" ? window.matchMedia(SHORT_WINDOW) : null);
  const [short, setShort] = useState(() => query()?.matches ?? false);
  useEffect(() => {
    const mq = query();
    if (!mq) return;
    const onChange = () => setShort(mq.matches);
    onChange();
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, []);
  return short;
}

const MAX_FILES = 9;

/** 要一起发的图片、文件：preview 是图片还在上传时就能看的本地缩略图；from 是建议卡上文档截图的原地址 */
type Pending = { key: number; name: string; att?: Attachment; error?: string; preview?: string; from?: string; size?: number; tooBig?: boolean };
type ChatMessage = InboxItem["message"];

/** 消息自己说的话：引用回复只取回复部分 */
const ownText = (m: ChatMessage) => (m.msg_type === "text" ? ownWords(m.content) : m.content);

/** 「回复 谁：『说了什么』」：一条建议回同一轮好几条消息时，列出是谁、几条 */
function roundLabel(msgs: ChatMessage[]): { who: string; text: string } {
  const names = [...new Set(msgs.map((m) => senderName(m)))];
  const who = names.length > 2 ? `${names.slice(0, 2).join("、")} 等` : names.join("、");
  if (msgs.length <= 1) return { who, text: msgs[0] ? ownText(msgs[0]) : "" };
  return { who: `${who}（${msgs.length} 条）`, text: msgs.map(ownText).join(" / ") };
}

const clip = (text: string, n: number) => (text.length > n ? `${text.slice(0, n)}…` : text);
/** 输入框里的文字从哪来：AI 建议、和 AI 的对话、自己打的 */
type Basis = "suggestion" | "chat" | "typed" | null;

interface Props {
  channel: InboxItem["message"]["channel"];
  groupId: string;
  groupName: string | null;
  /** 企业微信单聊：只能用这个号回，没有 @ */
  single?: SingleChat | null;
  canAutoSend: boolean;
  /** 当前要处理的客户消息（带 AI 建议）。 */
  focus: InboxItem | null;
  /** 这条建议回的同一轮客户消息（连发、几个人各说一句），按时间顺序；没有就是 focus 那一条 */
  round?: ChatMessage[];
  focusIndex: number;
  openTotal: number;
  onFocusStep: (delta: number) => void;
  onChanged: () => void;
  notify: (text: string) => void;
  /** 客户档案里只给内部看的提醒（如这个群对应产品线的维保已过期），显示在 AI 建议下方，不会进回复 */
  alerts?: string[];
  /** 管理员可以改这个群的主发送号 */
  admin?: boolean;
  /** 要放进输入框的文字（建工单后的回执、工单页「去回复客户」写好的回复）；key 变了才放 */
  inject?: { text: string; key: number } | null;
  /** 放进去了（父组件清掉，换群回来不再放） */
  onInjected?: () => void;
  /** 把这一轮转成工单：conversation 是自己点的，suggestion 是 AI 建议建单 */
  onTicket?: (source: "conversation" | "suggestion") => void;
  onOpenTicket?: (id: string) => void;
  /** 撤回后「重新编辑」：把撤回的内容放回输入框（seq 变了才放）；原来引用了消息的，引用也放回去 */
  refill?: { text: string; attachments: Attachment[]; suggestionId: string | null; quote?: QuoteBrief | null; seq: number } | null;
  /** 放回去了（父组件清掉，换群再回来不再放） */
  onRefilled?: () => void;
  /** 在聊天里点了某条消息的「引用」（seq 变了才放） */
  quoteReq?: { quote: QuoteBrief; seq: number } | null;
  /** 放上了（父组件清掉） */
  onQuoted?: () => void;
  /** 在聊天里点了某人的头像：在输入框光标处 @ 他（seq 变了才放） */
  atReq?: { message: ChatMessage; seq: number } | null;
  /** 放上了（父组件清掉） */
  onAtDone?: () => void;
  /** 群成员名单拿到了：告诉聊天记录哪些人的头像点了能 @（null 是名单还没拿到或拿不到） */
  onMembers?: (ids: Set<string> | null) => void;
  /** 会话页正在显示（切到工单等页面时会话页只是藏起来，这时页面上粘贴的截图不归这里） */
  active?: boolean;
}

/** 引用回复在各渠道怎么发出 */
const QUOTE_NOTE: Record<string, string> = {
  wecom: "发送电脑会在企业微信里引用这条；聊天里找不到它时，改成在回复开头写明引用的话",
  dingtalk: "在钉钉里按引用回复发出；引用不了时，改成在回复开头写明引用的话",
  feishu: "在飞书里按回复这条消息发出；回复不了时，改成在回复开头写明引用的话",
  popo: "泡泡里会在回复开头写明引用的话",
};

/** 本组的发送号发不了，问同事要不要改用别组在群里的号（不静默换组） */
type AltAgent = { agentId: string; label: string; message: string };

/** 会话底部：AI 建议 + 输入框（文字、图片、文件），确认后由发送电脑（企业微信）、飞书机器人，或工作台的钉钉、泡泡账号发到群里。 */
export default function Composer(props: Props) {
  const { channel, groupId, groupName, canAutoSend, focus, onChanged, notify } = props;
  // 发不了时的说法：企业微信是发消息用的企业微信没连上，飞书是机器人没连上，钉钉、泡泡是工作台用的账号没登录或没连上。
  // 同事们不在客户群里，没有「复制后自己发」这条路：发不了就请他们找人（SEND_HELP）
  const app = CHANNEL_LABEL[channel];
  const offline =
    channel === "feishu" ? "飞书机器人没连上" : channel === "popo" ? "工作台的泡泡账号没连上" : channel === "dingtalk" ? "工作台的钉钉账号没连上" : "发消息用的企业微信没连上";
  // 飞书、泡泡、钉钉由后端按群 id 直接发，不需要群名，也不经过发送电脑
  const direct = channel === "feishu" || channel === "popo" || channel === "dingtalk";
  // 上次在这个群没发出去的草稿（切走再回来、刷新后接着用；见 draft.ts）
  const [draft] = useState(() => loadDraft(channel, groupId));
  const [text, setText] = useState(draft?.text ?? "");
  const textNow = useRef(text); // 发送等回执时又打的字（send 里拿到的 text 是点发送那一刻的）
  textNow.current = text;
  const [files, setFiles] = useState<Pending[]>(() =>
    (draft?.files ?? []).map((f, i) => ({ key: -(i + 1), name: f.name, att: f.att, from: f.from, preview: f.preview, size: f.att.size })),
  );
  const [linked, setLinked] = useState<InboxItem | null>(null);
  // 引用回复：发出去时引用群里的这条消息
  const [quote, setQuote] = useState<QuoteBrief | null>(draft?.quote ?? null);
  // 草稿里的字按自己打的算：关联到正在处理的客户消息（换消息时跟着换）
  const [basis, setBasis] = useState<Basis>(draft?.text.trim() ? "typed" : null);
  const [unlinked, setUnlinked] = useState(draft?.unlinked ?? false); // 点了 ×，自己打字时不再自动关联
  const [chatOpen, setChatOpen] = useState(false);
  // 在建议卡上直接改过的回复（只算这条建议的这一版；换一版、改写后作废），采纳时用改好的
  const [edit, setEdit] = useState<{ id: string; base: string; text: string } | null>(null);
  const [detailOpen, setDetailOpen] = useState(loadDetailOpen);
  const [cardPrefs, setCardPrefs] = useState<CardPrefs>(loadCardPrefs);
  const shortWindow = useShortWindow();
  // 手机：建议平时收成一行，点开从底部弹出一层看全文（记的是打开了哪条，换了一条自动收起）
  const phone = usePhone();
  const [sheetFor, setSheetFor] = useState<string | null>(null);
  // 手机上点了「直接发送」：填进输入框的是这段话，等文档截图都备好就发；期间改了字就不自动发
  const [autoSend, setAutoSend] = useState<string | null>(null);
  // 展开的建议卡最多占聊天区（聊天记录 + 建议卡）一半高，多的在卡里滚动。
  // 自己点了「展开」「放大」的那条放大到只给聊天记录留一小条，收起再展开回到一半（泡泡 #51 魏璐璐：点了展开还是很小）
  const panelRef = useRef<HTMLDivElement>(null);
  const [panelTotal, setPanelTotal] = useState<number | null>(null);
  const [bigFor, setBigFor] = useState<string | null>(null); // 放大的是哪条建议
  const [clipped, setClipped] = useState(false); // 卡片装不下、要在里面滚动
  const [filledChat, setFilledChat] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // 刚发出的是自己写的答复、没用 AI 建议：问一句原因（可不点），每周复盘用
  const [askWhy, setAskWhy] = useState<{ id: string; at: number } | null>(null);
  // 这个群由哪个企业微信号发（几台发送电脑各登录一个号，按处理同事所在的组选）
  const [route, setRoute] = useState<SendRoute | null>(null);
  // 本组的号发不了、工作台建议改用别组的号：这是真要人选的情况，出提示条问一下（平常按发送就直接发）
  const [alt, setAlt] = useState<AltAgent | null>(null);
  const [dragging, setDragging] = useState(false);
  // 建议卡上的文档截图默认随回复发出，这里记技术支持点了「不发这张」的（按图片地址）
  const [skipDocs, setSkipDocs] = useState<Set<string>>(() => new Set());
  const [sendKey, setSendKey] = useState<SendKey>(loadSendKey);
  const [keyMenu, setKeyMenu] = useState(false);
  const [emojiOpen, setEmojiOpen] = useState(false);
  const emojiBox = useRef<HTMLDivElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const textInput = useRef<HTMLTextAreaElement>(null);
  const keyMenuBox = useRef<HTMLDivElement>(null);
  const seq = useRef(0);
  // @ 群成员
  // 企业微信由发送电脑在客户端里点选 @，飞书、钉钉由后端按成员 id 发 @，泡泡按成员邮箱发 @
  // 单聊里只有对方一个人，不用 @
  const canMention = !props.single && (channel === "wecom" || channel === "feishu" || channel === "dingtalk" || channel === "popo");
  const [members, setMembers] = useState<Member[] | null>(null);
  const [membersError, setMembersError] = useState<string | null>(null);
  const [picked, setPicked] = useState<Picked>(draft?.picked ?? {});
  const [caret, setCaret] = useState(0);
  const [dismissedAt, setDismissedAt] = useState<number | null>(null); // 按 Esc 关掉的那个 @ 不再弹
  const [menuIndex, setMenuIndex] = useState(0);
  const [menuLeft, setMenuLeft] = useState(0);
  const backdrop = useRef<HTMLDivElement>(null);
  const caretMark = useRef<HTMLSpanElement>(null);
  const inputBox = useRef<HTMLDivElement>(null);

  // 撤回后「重新编辑」：文字和图片、文件放回输入框，关联到正在处理的客户消息
  const refill = props.refill;
  useEffect(() => {
    if (!refill) return;
    setText(refill.text);
    setFiles(refill.attachments.map((att) => ({ key: ++seq.current, name: att.filename, att })));
    setQuote(refill.quote ?? null);
    setBasis(refill.text ? "typed" : null);
    setFilledChat(null);
    setAlt(null);
    // 撤回的是回复某条客户消息的：那条已回到待回复，重新发出时仍记为回复它；直接在会话里发的不关联
    const same = !!refill.suggestionId && focus?.suggestion?.id === refill.suggestionId;
    setLinked(same ? focus : null);
    setUnlinked(!refill.suggestionId);
    textInput.current?.focus();
    props.onRefilled?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refill?.seq]);

  // 点了聊天里某条消息的「引用」：放到输入框上方，光标放进输入框接着写回复
  useEffect(() => {
    const req = props.quoteReq;
    if (!req) return;
    setQuote(req.quote);
    setAlt(null);
    textInput.current?.focus();
    props.onQuoted?.();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.quoteReq?.seq]);

  // 点了聊天里某人的头像：@ 他。名单里有就用名单里的（同名时靠编号分清），没有就用消息上的名字
  useEffect(() => {
    const req = props.atReq;
    if (!req) return;
    props.onAtDone?.();
    if (!canMention) return;
    const who = memberOf(req.message, members ?? []);
    if (!who) return notify("拿不到这个人在群里的名字，没法 @ 他");
    atMember(who);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [props.atReq?.seq]);

  useEffect(() => {
    if (!canMention) return;
    let alive = true;
    fetchMembers(channel, groupId)
      .then((list) => alive && setMembers(list))
      .catch((e: Error) => alive && setMembersError(e.message));
    return () => {
      alive = false;
    };
  }, [canMention, channel, groupId]);

  // 告诉聊天记录哪些人的头像点了能 @：名单里没有的（发送号自己、已退群的人）点不了
  const onMembers = props.onMembers;
  useEffect(() => {
    onMembers?.(canMention && members?.length ? new Set(members.map((m) => m.id)) : null);
  }, [canMention, members, onMembers]);

  const spans = canMention ? findMentions(text, members ?? [], picked) : [];
  const typing = canMention && caret >= 0 ? activeQuery(text, caret) : null;
  const menuOpen = !!typing && typing.start !== dismissedAt;
  const menuList = menuOpen && members ? filterMembers(members, typing!.query) : [];

  // 成员列表对齐到 @ 所在的位置
  useLayoutEffect(() => {
    if (!menuOpen) return;
    const mark = caretMark.current;
    const width = inputBox.current?.clientWidth ?? 0;
    if (mark) setMenuLeft(Math.max(0, Math.min(mark.offsetLeft - (backdrop.current?.scrollLeft ?? 0), width - 320)));
  }, [menuOpen, typing?.start, text]);

  useEffect(() => setMenuIndex(0), [typing?.query, typing?.start]);

  // 手机上输入框平时一行高，跟着内容长高，最多到能看见的屏幕的三分之一
  useLayoutEffect(() => {
    const el = textInput.current;
    if (!el) return;
    el.style.height = "";
    if (phone) el.style.height = `${el.scrollHeight + el.offsetHeight - el.clientHeight}px`;
  }, [text, phone]);

  const syncCaret = () => {
    const el = textInput.current;
    if (el) setCaret(el.selectionStart === el.selectionEnd ? el.selectionStart : -1);
  };

  /** 把光标前正在输入的「@筛选文字」换成「@名字 」 */
  const pickMember = (m: Member) => {
    const el = textInput.current;
    if (!typing || !el) return;
    const end = caret;
    const insert = `@${m.name} `;
    const next = text.slice(0, typing.start) + insert + text.slice(end);
    const pos = typing.start + insert.length;
    setPicked((prev) => ({ ...prev, [m.name]: m }));
    onType(next);
    setCaret(pos);
    // 马上把光标放到「@名字 」后面：选完立刻接着打字时，字要打在空格后面
    el.value = next;
    el.setSelectionRange(pos, pos);
    requestAnimationFrame(() => {
      el.focus();
      el.setSelectionRange(pos, pos);
      setCaret(pos); // 程序改的光标不一定触发 select 事件
    });
  };

  /** 点了聊天里某人的头像：在光标处插入「@名字 」（已经 @ 了就不重复），光标放到后面接着写 */
  const atMember = (who: Member) => {
    const el = textInput.current;
    if (!el) return;
    const pos0 = el.selectionEnd ?? text.length;
    if (findMentions(text, members ?? [], { [who.name]: who, ...picked }).some((sp) => sp.member.name === who.name)) {
      notify(`回复里已经 @ 了「${who.name}」`);
      el.focus();
      return;
    }
    setPicked((prev) => ({ ...prev, [who.name]: who }));
    const before = text.slice(0, pos0);
    const after = text.slice(pos0);
    const insert = `${before && !/\s$/.test(before) ? " " : ""}@${who.name}${/^\s/.test(after) ? "" : " "}`;
    const next = before + insert + after;
    const pos = before.length + insert.length + (/^\s/.test(after) ? 1 : 0);
    setDismissedAt(null);
    onType(next);
    setCaret(pos);
    el.value = next;
    el.setSelectionRange(pos, pos);
    requestAnimationFrame(() => {
      el.focus();
      el.setSelectionRange(pos, pos);
      setCaret(pos); // 程序改的光标不一定触发 select 事件
    });
  };

  /** 在光标处打一个 @，弹出成员列表 */
  const startMention = () => {
    const el = textInput.current;
    if (!el) return;
    const at = el.selectionStart ?? text.length;
    const before = text.slice(0, at);
    const insert = before && !/\s$/.test(before) ? " @" : "@";
    const next = before + insert + text.slice(el.selectionEnd ?? at);
    const pos = at + insert.length;
    setDismissedAt(null);
    onType(next);
    setCaret(pos);
    el.value = next;
    el.setSelectionRange(pos, pos);
    requestAnimationFrame(() => {
      el.focus();
      el.setSelectionRange(pos, pos);
      setCaret(pos); // 程序改的光标不一定触发 select 事件
    });
  };

  /** 这条建议回的是哪几条消息：正在处理的那条用整轮，其他的就是它自己 */
  const roundOf = (item: InboxItem | null): ChatMessage[] => {
    if (!item) return [];
    const same = !!item.suggestion && item.suggestion.id === focus?.suggestion?.id;
    return same && props.round?.length ? props.round : [item.message];
  };
  /** 这一轮里提问的客户（去重），回复开头要 @ 的人 */
  const askersOf = (item: InboxItem | null): Member[] => {
    if (!canMention) return [];
    const out: Member[] = [];
    for (const m of roundOf(item)) {
      const who = m.from_customer ? memberOf(m, members ?? []) : null;
      if (who && !out.some((x) => x.name === who.name)) out.push(who);
    }
    return out;
  };

  /** 输入框里只有先点头像 @ 好的人、还没写回复：采纳建议时把这些 @ 留在开头，不被建议盖掉 */
  const keptAts = (): string => {
    if (!spans.length) return "";
    let rest = text;
    for (const sp of [...spans].reverse()) rest = rest.slice(0, sp.start) + rest.slice(sp.end);
    return rest.trim() ? "" : `${spans.map((sp) => text.slice(sp.start, sp.end)).join(" ")} `;
  };

  /** 在回复开头 @ 提问的客户（已经 @ 了就不重复） */
  const withAt = (content: string, item: InboxItem | null): string => {
    const missing = askersOf(item).filter((who) => !content.includes(`@${who.name}`));
    if (!missing.length) return content;
    setPicked((prev) => ({ ...prev, ...Object.fromEntries(missing.map((who) => [who.name, who])) }));
    return `${missing.map((who) => `@${who.name} `).join("")}${content}`;
  };

  const uploading = files.some((f) => !f.att && !f.error);
  const ready = files.filter((f) => f.att).map((f) => f.att!);
  const readyImages = ready.filter(isImage);
  const viewImage = useImageViewer();
  const hasContent = !!text.trim() || ready.length > 0;
  // 企业微信的发送电脑靠群名找群；飞书、泡泡、钉钉按群 id 发，不需要群名
  // 引用回复要有文字（引用挂在文字上）
  const quoteNeedsText = !!quote && !text.trim();
  const canSend = canAutoSend && hasContent && !uploading && !quoteNeedsText && (!!groupName || direct);

  // 发送快捷键菜单：点别处或按 Esc 收起
  useEffect(() => {
    if (!keyMenu) return;
    const onDown = (e: MouseEvent) => {
      if (!keyMenuBox.current?.contains(e.target as Node)) setKeyMenu(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setKeyMenu(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [keyMenu]);

  // 表情面板：点别处或按 Esc 收起
  useEffect(() => {
    if (!emojiOpen) return;
    const onDown = (e: MouseEvent) => {
      if (!emojiBox.current?.contains(e.target as Node)) setEmojiOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setEmojiOpen(false);
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [emojiOpen]);

  /** 在光标处插入一个表情（选中了文字就替换掉），光标放到表情后面接着写 */
  const insertEmoji = (emoji: string) => {
    const el = textInput.current;
    const start = el?.selectionStart ?? text.length;
    const end = el?.selectionEnd ?? start;
    const next = text.slice(0, start) + emoji + text.slice(end);
    const pos = start + emoji.length;
    setEmojiOpen(false);
    onType(next);
    setCaret(pos);
    if (!el) return;
    el.value = next;
    el.setSelectionRange(pos, pos);
    requestAnimationFrame(() => {
      el.focus();
      el.setSelectionRange(pos, pos);
      setCaret(pos); // 程序改的光标不一定触发 select 事件
    });
  };

  const pickSendKey = (key: SendKey) => {
    setSendKey(key);
    saveSendKey(key);
    setKeyMenu(false);
    textInput.current?.focus();
  };

  const addFiles = (list: FileList | File[]) => {
    const room = MAX_FILES - files.length;
    const picked = Array.from(list).slice(0, Math.max(0, room));
    if (list.length > picked.length) notify(`一次最多发 ${MAX_FILES} 个图片或文件`);
    for (const file of picked) {
      const key = ++seq.current;
      const name = file.name || "粘贴的图片.png";
      const preview = file.type.startsWith("image/") ? URL.createObjectURL(file) : undefined;
      // 先看大小：这个群的渠道发不了、或超过工作台上限的，不用等传完才报错
      const tooBig = sizeProblem(name, file, channel);
      if (tooBig) {
        setFiles((prev) => [...prev, { key, name, preview, size: file.size, error: tooBig.short, tooBig: true }]);
        notify(tooBig.full);
        continue;
      }
      setFiles((prev) => [...prev, { key, name, preview, size: file.size }]);
      uploadAttachment(file.name ? file : new File([file], name, { type: file.type }))
        .then((att) => setFiles((prev) => prev.map((f) => (f.key === key ? { ...f, att } : f))))
        .catch((e: Error) => setFiles((prev) => prev.map((f) => (f.key === key ? { ...f, error: e.message } : f))));
    }
    setAlt(null);
  };

  const removeFile = (f: Pending) => {
    if (f.preview?.startsWith("blob:")) URL.revokeObjectURL(f.preview);
    setFiles((prev) => prev.filter((x) => x.key !== f.key));
  };

  /**
   * 粘贴、拖进来的截图和文件：加到要发的内容里，和文字一起发出。
   * from：input 输入框里粘的；page 光标不在输入框时在会话页任意处粘的；chat「修改」小窗里粘的
   */
  const takeFiles = (list: File[], from: "input" | "page" | "chat") => {
    if (!canAutoSend) {
      notify(`${offline}，消息发不出去。${SEND_HELP}`);
      return;
    }
    addFiles(list);
    if (from === "chat") notify("图片已加到下方要发的内容里，会和回复一起发出");
    if (from === "page") textInput.current?.focus();
  };
  const takeFilesRef = useRef(takeFiles);
  takeFilesRef.current = takeFiles;
  const activeRef = useRef(props.active !== false);
  activeRef.current = props.active !== false;

  // 截完图回到工作台，光标不在任何输入框里时直接 Ctrl/Cmd+V 也能贴进来（开着弹窗时不管）。
  // 会话页藏起来时（在工单等页面上粘贴）不管：截图归那个页面，不能悄悄进了这个群要发的内容
  useEffect(() => {
    const onPaste = (e: ClipboardEvent) => {
      if (!activeRef.current || e.defaultPrevented || isEditable(e.target) || document.querySelector('[role="dialog"]')) return;
      const list = clipboardFiles(e.clipboardData);
      if (!list.length) return;
      e.preventDefault();
      takeFilesRef.current(list, "page");
    };
    document.addEventListener("paste", onPaste);
    return () => document.removeEventListener("paste", onPaste);
  }, []);

  // 建议卡上的文档截图加入回复：后台去公开帮助文档下载成附件，和手动加的图片一样随回复发出。
  // adopting：点「采纳」时自动带上，发不了图（发送电脑不在线等）或放不下时不提示、只带文字；
  // 之前采纳别的建议带进来的文档截图换掉（自己粘贴、拖进来的图和文件不动）
  const addDocImages = (images: DocImage[], adopting = false) => {
    if (!canAutoSend) {
      if (!adopting) notify(`${offline}，消息发不出去。${SEND_HELP}`);
      return;
    }
    const urls = new Set(images.map((img) => img.url));
    // 留下的：不是文档截图的；这次要的图里已经下载好或正在下载的；手动加图时别的文档截图也留着
    const keep = files.filter((f) => !f.from || urls.has(f.from) || !adopting);
    const have = new Set(keep.filter((f) => f.from).map((f) => f.from!));
    const want = images.filter((img) => !have.has(img.url)).slice(0, Math.max(0, MAX_FILES - keep.length));
    if (want.length < images.filter((img) => !have.has(img.url)).length && !adopting) notify(`一次最多发 ${MAX_FILES} 个图片或文件`);
    // 缩略图直接用帮助文档上的原图地址，和粘贴的截图一样大小显示
    const added = want.map((img) => ({ key: ++seq.current, name: `${img.section || img.doc_title}.png`, from: img.url, preview: img.url }));
    const keepKeys = new Set(keep.map((f) => f.key));
    if (keep.length === files.length && !added.length) return;
    setFiles((prev) => [...prev.filter((f) => keepKeys.has(f.key) || !files.some((x) => x.key === f.key)), ...added]);
    for (const f of added) {
      attachFromUrl(f.from)
        .then((att) => setFiles((prev) => prev.map((x) => (x.key === f.key ? { ...x, att } : x))))
        .catch((e: Error) => {
          // 下载不到的文档截图直接去掉（文字照常发），不留一张「上传失败」在输入框上面
          setFiles((prev) => prev.filter((x) => x.key !== f.key));
          setAutoSend(null); // 少了图：不自动发，让同事看一眼再点发送
          notify(`有一张文档截图没取到，已去掉：${e.message}`);
        });
    }
  };

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await fn();
      onChanged();
    } catch (e) {
      notify(`操作失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  const reset = () => {
    // 发出去了：草稿马上删掉（发送中切到别的群时这里已经不在页面上，靠下面的记草稿删不掉）
    clearDraft(channel, groupId);
    setText("");
    setPicked({});
    setDismissedAt(null);
    files.forEach((f) => f.preview?.startsWith("blob:") && URL.revokeObjectURL(f.preview));
    setFiles([]);
    setLinked(null);
    setQuote(null);
    setBasis(null);
    setUnlinked(false);
    setFilledChat(null);
    setAlt(null);
  };

  // 建完工单的回执、工单页写好的回复：放进输入框，关联正在处理的客户消息，同事看过按发送才发
  useEffect(() => {
    const inj = props.inject;
    if (!inj) return;
    const item = focus?.suggestion ? focus : null;
    setText(withAt(inj.text, item));
    setLinked(item);
    setBasis("typed");
    setUnlinked(false);
    setFilledChat(null);
    setAlt(null);
    textInput.current?.focus();
    props.onInjected?.();
  }, [props.inject?.key]); // 只在有新的文字要放时执行

  // 换了要回复的客户消息：自己打的字跟着关联到新的那条，对话小窗收起
  const focusId = focus?.suggestion?.id ?? null;
  useEffect(() => {
    setChatOpen(false);
    if (basis === "typed" && !unlinked) setLinked(focus);
  }, [focusId]); // 只在换消息时执行

  const loadRoute = () => {
    if (!canAutoSend || channel !== "wecom") return setRoute(null);
    fetchSendRoute(channel, groupId)
      .then(setRoute)
      .catch(() => setRoute(null)); // 查不到就不显示由哪个号发，发送时由工作台决定
  };
  useEffect(loadRoute, [channel, groupId, canAutoSend]);

  // 没发出去的内容随时记成这个群的草稿，切走再回来、刷新后接着用；都删光了草稿也删掉
  useEffect(() => {
    saveDraft(channel, groupId, {
      text,
      quote,
      picked,
      unlinked,
      files: files
        .filter((f) => f.att && !f.error)
        .map((f) => ({ name: f.name, att: f.att!, from: f.from, preview: f.preview?.startsWith("blob:") ? undefined : f.preview })),
    });
  }, [channel, groupId, text, quote, picked, unlinked, files]);

  const send = (agentId?: string) =>
    run(async () => {
      try {
        await sendToGroup({
          channel,
          group_id: groupId,
          content: text.trim(),
          attachment_ids: ready.map((a) => a.id),
          suggestion_id: linked?.suggestion?.id ?? null,
          via_chat: basis === "chat",
          mentions: toRefs(spans),
          agent_id: agentId ?? null,
          quote_message_id: quote?.message_id ?? null,
        }, () => notify("工作台后台正在更新，几秒后自动重发，不用再点"));
      } catch (e) {
        if (!(e instanceof ConfirmAgentError)) throw e;
        // 本组的号发不了：问要不要改用别组的号（客户会看到由别的号回复，要人拿主意）
        setAlt({ agentId: e.agentId, label: e.label, message: e.message });
        return;
      } finally {
        loadRoute(); // 发送电脑可能刚上线或掉线，下面「由哪个号发」跟着更新
      }
      const typed = textNow.current;
      const sent = linked?.suggestion;
      const latest = sent && focus?.suggestion?.id === sent.id ? focus.suggestion : sent;
      if (latest?.content && basis === "typed" && replyKindOf(text) === "answer") setAskWhy({ id: latest.id, at: Date.now() });
      else setAskWhy(null);
      reset();
      // 等回执的这一会儿又接着打了字：只清掉发出去的那段，新打的留在输入框里
      if (typed !== text) setText(typed.startsWith(text) ? typed.slice(text.length).replace(/^\s+/, "") : typed);
      notify(props.single ? `正在用「${props.single.account_name}」发给 ${props.single.contact_name}` : "正在发送到群里");
    });

  // 按发送键或点「发送」：直接发出，不再弹确认条
  const submit = () => {
    if (busy || !hasContent) return;
    if (quoteNeedsText) return notify("引用回复要写几句文字");
    if (uploading) return notify("图片或文件还在上传，传完再发");
    if (!groupName && !direct) return notify("还不知道这个群的名字，无法自动发送");
    if (alt) return notify(`要改用「${alt.label}」发，请点提示条上的按钮`);
    send();
  };

  // 发不出去（没连上）时复制文字，好贴给能帮忙发的人。发得出去时没有这个按钮：同事们不在客户群里，
  // 没有「复制后自己发」这条路（12-08 用户要求去掉发得出去时那个让同事自己复制去发的按钮）
  const copyOnly = () =>
    run(async () => {
      const content = text.trim();
      const at = toRefs(findMentions(content, members ?? [], picked));
      // 先复制：复制不了时输入框里的字、引用、附件都留着，也不记成已采纳
      if (!(await copyText(content))) return notify("复制失败，请手动选择文字复制");
      if (linked?.suggestion) await adopt(linked.suggestion.id, content, false, basis === "chat", at);
      reset();
      notify(`已复制，消息还没发出去。${SEND_HELP}`);
    });

  // 按发送键：直接发出
  const onKeyDown = (e: ReactKeyboardEvent<HTMLTextAreaElement>) => {
    const composing = e.nativeEvent.isComposing || e.keyCode === 229;
    // 成员列表开着：上下选人，Enter / Tab 选中，Esc 关掉
    if (menuOpen && !composing) {
      if (e.key === "Escape") {
        e.preventDefault();
        setDismissedAt(typing!.start);
        return;
      }
      if (menuList.length && (e.key === "ArrowDown" || e.key === "ArrowUp")) {
        e.preventDefault();
        const d = e.key === "ArrowDown" ? 1 : -1;
        setMenuIndex((i) => (i + d + menuList.length) % menuList.length);
        return;
      }
      if (menuList.length && (e.key === "Enter" || e.key === "Tab") && !e.shiftKey) {
        e.preventDefault();
        pickMember(menuList[Math.min(menuIndex, menuList.length - 1)]);
        return;
      }
    }
    // 退格紧跟在「@名字」后面：整个删掉，和企业微信里一样
    if (e.key === "Backspace" && !composing && !e.altKey && !e.metaKey && !e.ctrlKey) {
      const el = e.currentTarget;
      const pos = el.selectionStart;
      if (pos === el.selectionEnd) {
        const hit = spans.find((s) => s.end === pos || (s.end + 1 === pos && text[s.end] === " "));
        if (hit) {
          e.preventDefault();
          onType(text.slice(0, hit.start) + text.slice(pos));
          setCaret(hit.start);
          requestAnimationFrame(() => el.setSelectionRange(hit.start, hit.start));
          return;
        }
      }
    }
    if (e.key === "Escape" && alt) {
      e.preventDefault();
      setAlt(null);
      return;
    }
    if (e.key !== "Enter" || e.altKey) return;
    if (phone) return; // 手机键盘上的回车只换行，点「发送」才发，免得写一半误发
    // 输入法选字时按的回车只是把字母上屏，不算发送
    if (e.nativeEvent.isComposing || e.keyCode === 229) return;
    const mod = e.ctrlKey || e.metaKey;
    const isSendKey = !e.shiftKey && (sendKey === "enter" ? !mod : mod);
    if (!isSendKey) {
      // Enter 发送时，Command/Ctrl+Enter 和 Shift+Enter 一样换行
      if (sendKey === "enter" && mod) {
        e.preventDefault();
        const el = e.currentTarget;
        el.setRangeText("\n", el.selectionStart, el.selectionEnd, "end");
        setText(el.value);
        setAlt(null);
      }
      return;
    }
    // 发不出去（没连上）时发送键照常换行
    if (!canAutoSend) return;
    e.preventDefault();
    if (e.repeat) return;
    submit();
  };

  /** 这条建议要随回复发出的文档截图：卡上挑好的，去掉点了「不发这张」的 */
  const docImagesOf = (item: InboxItem | null): DocImage[] =>
    (item?.suggestion?.images ?? []).filter((img) => !skipDocs.has(img.url));

  /** 建议卡上点「不发这张」/「发这张」：回复已经填进输入框的，输入框里的图跟着去掉或加上 */
  const toggleDocImage = (img: DocImage) => {
    const skip = !skipDocs.has(img.url);
    setSkipDocs((prev) => {
      const next = new Set(prev);
      if (skip) next.add(img.url);
      else next.delete(img.url);
      return next;
    });
    if (skip) setFiles((prev) => prev.filter((f) => f.from !== img.url));
    else if (linked?.suggestion?.id === focus?.suggestion?.id && basis) addDocImages([img]);
  };

  /**
   * 采纳：建议填进输入框（开头 @ 提问的客户），光标放到最后，可以再改，按发送键发出。
   * 建议卡上的文档截图默认一起带上（和售后数字人一样配图），不要的在卡上点「不发这张」或在输入框上方点 × 去掉。
   */
  const editedOf = (sug: InboxItem["suggestion"] | null | undefined) =>
    sug && edit && edit.id === sug.id && edit.base === (sug.content ?? "") ? edit.text : null;
  const applySuggestion = (item: InboxItem, short = false, direct = false) => {
    const body = short ? item.suggestion?.short_reply ?? "" : editedOf(item.suggestion) ?? item.suggestion?.content ?? "";
    const content = withAt(keptAts() + body, item);
    addDocImages(docImagesOf(item), true);
    setText(content);
    setLinked(item);
    setBasis("suggestion");
    setFilledChat(null);
    setAlt(null);
    setSheetFor(null);
    setAutoSend(direct ? content : null);
    if (direct) return; // 直接发的不弹键盘
    requestAnimationFrame(() => {
      const el = textInput.current;
      if (!el) return;
      el.focus();
      el.setSelectionRange(content.length, content.length);
      el.scrollTop = el.scrollHeight;
    });
  };

  // 直接发送：截图还在取就等一等，备好了走和点「发送」一样的流程
  useEffect(() => {
    if (autoSend === null) return;
    if (text !== autoSend) return setAutoSend(null);
    if (uploading || busy) return;
    setAutoSend(null);
    submit();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoSend, text, uploading, busy]);

  const fillFromChat = (content: string) => {
    if (!focus) return;
    setSheetFor(null);
    addDocImages(docImagesOf(focus), true);
    setText(withAt(keptAts() + content, focus));
    setLinked(focus);
    setBasis("chat");
    setAlt(null);
    textInput.current?.focus();
  };

  /** 先回一句接住：填进输入框、关联这一轮，自己按发送。AI 写好后建议还在，正式答复接着用 */
  const fillAck = () => {
    if (!focus) return;
    const content = withAt(keptAts() + ACK_TEXT, focus);
    setText(content);
    setLinked(focus);
    setBasis("typed");
    setAlt(null);
    requestAnimationFrame(() => {
      const el = textInput.current;
      if (!el) return;
      el.focus();
      el.setSelectionRange(content.length, content.length);
    });
  };

  // 问原因的条 20 秒后自己收起；接着打字或换群也收起，不打扰
  useEffect(() => {
    if (!askWhy) return;
    const t = window.setTimeout(() => setAskWhy(null), 20_000);
    return () => window.clearTimeout(t);
  }, [askWhy]);
  useEffect(() => setAskWhy(null), [channel, groupId]);
  const tellWhy = (reason: UnusedReason) => {
    if (!askWhy) return;
    const id = askWhy.id;
    setAskWhy(null);
    setUnusedReason(id, reason).then(
      () => notify("记下了，每周复盘时会看"),
      () => {
        /* AI 后来判断意思一样、算采纳了，就不用记原因 */
      },
    );
  };

  const onType = (value: string) => {
    setText(value);
    setAlt(null);
    if (value.trim()) setAskWhy(null);
    if (!value.trim()) {
      if (basis === "typed") {
        setBasis(null);
        if (!unlinked) setLinked(null);
      }
      return;
    }
    // 自己打的回复也关联到正在处理的客户消息，发出后记为已回复（可以点 × 取消关联）
    if (!basis) {
      setBasis("typed");
      if (!linked && !unlinked && focus?.suggestion) setLinked(focus);
    }
  };

  const s = focus?.suggestion;
  const st = s ? cardStatus(s) : null;
  const awaiting = !!s?.awaiting_answer; // 已先接住，等正式答复
  const edited = editedOf(s);
  const replyText = edited ?? s?.content ?? "";
  // AI 的一句话版本：和全文不一样才单独给
  const shortText = s?.short_reply?.trim() && s.short_reply.trim() !== (s.content ?? "").trim() ? s.short_reply.trim() : null;
  const inUse = !!s && linked?.suggestion?.id === s.id && basis === "suggestion"; // 建议已填进输入框，面板收起
  const maybeNoReply = !!s && !awaiting && st === "ready" && s.needs_reply === false && !s.reopened_by;
  const basisInfo = s ? knowledgeBasis(s) : null;
  const verdict = s ? verdictOf(s, maybeNoReply, basisInfo!.tone !== "warn") : null;
  const canAdopt = !!s && st === "ready" && !!s.content && !inUse;
  // 输入框里带着的、这条建议的文档截图张数
  const docShots = s?.images ? files.filter((f) => f.from && !f.error && s.images!.some((img) => img.url === f.from)).length : 0;
  const toggleDetail = () =>
    setDetailOpen((v) => {
      try {
        localStorage.setItem(DETAIL_KEY, v ? "0" : "1");
      } catch {
        /* 记不住也不影响使用 */
      }
      return !v;
    });
  // 收起 / 展开：把握高的一类、把握低的一类，宽屏、矮窗口各记各的
  const cardTier = verdict && (verdict.tone === "ok" || verdict.tone === "mid") ? "high" : "low";
  const cardKey = `${shortWindow ? "short" : "wide"}:${cardTier}`;
  const cardOpen = cardPrefs[cardKey] ?? (!shortWindow && cardTier === "high");
  const toggleCard = () => {
    if (phone) return setSheetFor(sheetFor === s?.id ? null : s?.id ?? null);
    setBigFor(!cardOpen && s ? s.id : null); // 从一行点开的这条直接放大
    const next = { ...cardPrefs, [cardKey]: !cardOpen };
    setCardPrefs(next);
    try {
      localStorage.setItem(CARD_KEY, JSON.stringify(next));
    } catch {
      /* 记不住也不影响使用 */
    }
  };
  // 生成中只有一句话，也收成一行；生成好了按上面的选择
  const oneLine = !!s && (st === "generating" || (st === "ready" && !(phone ? sheetFor === s.id : cardOpen)));
  const sheet = phone && !!s && st === "ready" && !oneLine; // 手机上从底部弹出的那一层
  const hasPanel = !!focus && !!s;
  useLayoutEffect(() => {
    const panel = panelRef.current;
    const list = panel?.closest(".chat-pane")?.querySelector<HTMLElement>(".chat-list");
    if (!panel || !list || typeof ResizeObserver === "undefined") return;
    // 聊天记录区是弹性高度：卡片变高它就变矮，两者加起来不变，按这个总高算一半
    const measure = () => {
      const total = list.getBoundingClientRect().height + panel.getBoundingClientRect().height;
      setPanelTotal(total);
    };
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(list);
    ro.observe(panel);
    return () => ro.disconnect();
  }, [hasPanel]);
  const big = !!s && bigFor === s.id;
  const panelMax = panelTotal === null ? null : Math.max(160, big ? panelTotal - CHAT_KEEP : Math.floor(panelTotal / 2));
  useLayoutEffect(() => {
    const panel = panelRef.current;
    setClipped(!!panel && !oneLine && panel.scrollHeight > panel.clientHeight + 2);
  });
  /** 换一版：整条建议重新生成（重新查知识、重新写），修改小窗收起 */
  const redo = () => {
    if (!s) return;
    setChatOpen(false);
    run(() => regenerate(s.id));
  };
  /** 无需回复：AI 判断可能不用回时是主按钮，平时做成不显眼的文字按钮 */
  const dismissButton = (strong: boolean) =>
    s && (
      <button
        className={strong ? "primary" : "ghost"}
        disabled={busy}
        title="客户只是确认、致谢之类，不用回复。这一轮不再生成建议，采纳统计记为无需回复"
        onClick={() => run(() => dismiss(s.id))}
      >
        无需回复
      </button>
    );
  // 已接住、等正式答复：客户说好了、自己解决了，同事能把这一轮标掉（泡泡 #83 姜瑜；无需回复只给还没回过的轮次）
  const waiveButton = () =>
    s && (
      <button
        className="ghost"
        disabled={busy}
        title="客户已经说好了或自己解决了，这一轮不用再正式答复。建议卡收起，前面接住的那句照常记着"
        onClick={() => run(() => waive(s.id))}
      >
        不用再答复
      </button>
    );
  // 飞书、钉钉按选中的成员 id、泡泡按邮箱发 @，同名不会 @ 错；企业微信靠发送电脑按名字点选，同名时可能选不中
  const atDup = channel === "wecom" ? [...new Set(spans.filter((sp) => sp.member.ambiguous).map((sp) => sp.member.name))] : [];
  const askersToAt = askersOf(linked).filter((who) => !spans.some((sp) => sp.member.name === who.name));
  const focusAskers = s?.content ? askersOf(focus).filter((who) => !s.content!.includes(`@${who.name}`)) : [];
  const focusLabel = roundLabel(roundOf(focus));
  const linkedLabel = roundLabel(roundOf(linked));
  // AI 结合上下文补全的问题：和客户原话一样就不用再显示
  const question = s?.question?.trim() && s.question.trim() !== focusLabel.text.trim() ? s.question.trim() : null;
  // 管理员：指定这个群、这个组以后固定由哪个号发（空 = 自动，取最近在群里回复过的号）
  const pickPrimary = (agentId: string | null) =>
    run(async () => {
      await setSendRoute(channel, groupId, route?.team_id ?? null, agentId);
      loadRoute();
      notify(agentId ? "已改好这个群的主发送号" : "这个群改回自动选发送号");
    });

  const aiNav = props.focusIndex < 0 && props.openTotal > 0 ? (
    <span className="ai-nav">
      <button className="link" title="去回还没回复的客户消息" onClick={() => props.onFocusStep(1)}>
        还有 {props.openTotal} 条待回复 ›
      </button>
    </span>
  ) : props.openTotal > 1 && (
    <span className="ai-nav">
      <button className="link" disabled={props.focusIndex <= 0} onClick={() => props.onFocusStep(-1)} aria-label="上一条待回复">‹</button>
      <span className="ai-nav-word">待回复 </span>
      {props.focusIndex + 1}/{props.openTotal}
      <button className="link" disabled={props.focusIndex >= props.openTotal - 1} onClick={() => props.onFocusStep(1)} aria-label="下一条待回复">›</button>
    </span>
  );

  const what = [
    text.trim() && "文字",
    readyImages.length && `${readyImages.length} 张图片`,
    ready.length - readyImages.length && `${ready.length - readyImages.length} 个文件`,
  ].filter(Boolean).join("、");

  return (
    <div
      className={`composer ${dragging ? "dragging" : ""}`}
      data-unsaved={files.some((f) => !f.from) ? "1" : undefined} // 自己加的附件还没发：上线新版时不自动刷新页面
      onDragOver={(e) => {
        if (!e.dataTransfer.types.includes("Files")) return;
        e.preventDefault(); // 拖文件进来不让浏览器直接打开它
        if (canAutoSend) setDragging(true);
        else e.dataTransfer.dropEffect = "none";
      }}
      onDragLeave={() => setDragging(false)}
      onDrop={(e) => {
        setDragging(false);
        if (!e.dataTransfer.files.length) return;
        e.preventDefault();
        takeFiles(Array.from(e.dataTransfer.files), "input");
      }}
    >
      {sheet && <div className="sheet-mask" onClick={() => setSheetFor(null)} />}
      {/* 手机上采纳后就不留这一行了，地方让给输入框 */}
      {focus && s && !(phone && inUse) && (
        <div
          ref={panelRef}
          className={`ai-panel ${st} ${oneLine ? "one-line" : ""} ${awaiting ? "awaiting" : ""} ${sheet ? "sheet" : ""}`}
          role={sheet ? "dialog" : undefined}
          aria-label={sheet ? "AI 建议" : undefined}
          style={!oneLine && !phone && panelMax ? { maxHeight: panelMax } : undefined}
        >
          {oneLine ? (
            /* 收起时只占一行：结论、把握、回复开头，旁边直接能采纳、展开 */
            <div className="ai-line">
              <b className="ai-mark">AI 建议</b>
              <DutyTag s={s} compact />
              {awaiting && <AckTag s={s} />}
              {st === "generating" ? (
                <>
                  <GeneratingHint s={s} />
                  {!awaiting && !text.trim() && (
                    <button
                      className="link ack-chip"
                      title="客户在等：先回一句接住，按发送发出。AI 写好后建议还在，正式答复照样能用"
                      onClick={() => fillAck()}
                    >
                      先填「{ACK_TEXT}」
                    </button>
                  )}
                </>
              ) : inUse ? (
                <>
                  <span className="verdict ok">已采纳</span>
                  <span className="ai-preview static">
                    {docShots > 0 ? `文字和 ${docShots} 张文档截图在下方输入框，确认后一起发送` : "已填进下方输入框，可以再改改"}
                  </span>
                </>
              ) : (
                <>
                  <span className={`verdict ${verdict!.tone}`} title={verdict!.title}>
                    {verdict!.label}
                  </span>
                  {s.confidence && !maybeNoReply && (
                    <span className={`meter lv${LEVEL[s.confidence]}`} title="AI 自己估计的把握">
                      <i />
                      <i />
                      <i />
                      {CONFIDENCE[s.confidence]}
                    </span>
                  )}
                  {props.alerts && props.alerts.length > 0 && (
                    <button className="line-flag warn" title={`仅内部：客户档案 ${props.alerts.join("；")}。点开看`} onClick={toggleCard}>
                      内部提醒
                    </button>
                  )}
                  {s.ticket_hint && !s.ticket && props.onTicket && (
                    <button className="line-flag" title={`建议建工单：${s.ticket_hint}。点开看`} onClick={toggleCard}>
                      建议建工单
                    </button>
                  )}
                  <button className="ai-preview" title="点开看完整建议" onClick={toggleCard}>
                    {s.content ? (phone && shortText && edited === null ? shortText : replyText) : "AI 没有写回复"}
                  </button>
                </>
              )}
              {aiNav}
              <div className="actions">
                {st === "generating" && !awaiting && dismissButton(false)}
                {awaiting && waiveButton()}
                {st === "ready" && maybeNoReply && dismissButton(true)}
                {canAdopt && !phone && (
                  <button className={maybeNoReply ? "" : "primary"} disabled={busy} title="把完整回复填进输入框" onClick={() => applySuggestion(focus)}>
                    采纳
                  </button>
                )}
                {canAdopt && !phone && shortText && (
                  <button disabled={busy} title={`只把一句话版本填进输入框：${shortText}`} onClick={() => applySuggestion(focus, true)}>
                    只用一句话
                  </button>
                )}
                {st === "ready" && (
                  <button
                    className="ai-fold"
                    aria-expanded={false}
                    title="展开看完整建议。下次同类建议也按展开显示，只记在你自己的浏览器里"
                    onClick={toggleCard}
                  >
                    展开
                  </button>
                )}
              </div>
            </div>
          ) : (
            /* 第一块：这是 AI 写的建议，回的是谁 */
            <div className="ai-head">
              <b className="ai-mark">AI 建议</b>
              <span className="ai-for" title={roundOf(focus).map((m) => `${senderName(m)}：${m.content}`).join("\n")}>
                回复 {focusLabel.who}
              </span>
              <DutyTag s={s} />
              {awaiting && <AckTag s={s} />}
              {aiNav}
              {st === "ready" && clipped && !big && !phone && (
                <button className="ai-fold ai-grow" title="卡片放大，聊天记录只留最后几条；收起后再展开回到原来大小" onClick={() => setBigFor(s.id)}>
                  放大
                </button>
              )}
              {st === "ready" && (
                <button
                  className="ai-fold"
                  aria-expanded
                  title="收起成一行，下次同类建议也按收起显示，只记在你自己的浏览器里"
                  onClick={toggleCard}
                >
                  收起
                </button>
              )}
            </div>
          )}

          {st === "failed" && <p className="sug-state err">生成失败：{s.error}</p>}
          {!oneLine && inUse && (
            <p className="sug-state ok">
              {docShots > 0
                ? `已采纳，文字和 ${docShots} 张文档截图填进了下方输入框，不要的图点 × 去掉，确认后一起发送。`
                : "已采纳，填进了下方输入框，可以再改改，确认后发送。"}
            </p>
          )}

          {!oneLine && !inUse && st === "ready" && (
            <div className="sug-grid">
              {/* 第二块：能不能直接用 */}
              <span className="sug-label">能否直接用</span>
              <div className="sug-cell">
                <div className="sug-verdict">
                  <span className={`verdict ${verdict!.tone}`} title={verdict!.title}>
                    {verdict!.label}
                  </span>
                  {s.confidence && !maybeNoReply && (
                    <span className={`meter lv${LEVEL[s.confidence]}`} title="AI 自己估计的把握">
                      <i />
                      <i />
                      <i />
                      {CONFIDENCE[s.confidence]}
                    </span>
                  )}
                  <span className={`basis ${basisInfo!.tone}`} title={basisInfo!.title}>{basisInfo!.text}</span>
                  <button
                    className={`link sug-more ${detailOpen ? "on" : ""}`}
                    aria-expanded={detailOpen}
                    title="AI 的理由、查的哪个产品的知识、依据了哪些资料"
                    onClick={toggleDetail}
                  >
                    详情
                  </button>
                </div>
                {s.ticket_hint && !s.ticket && props.onTicket && (
                  <p className="ticket-hint">
                    <b>建议建工单</b>
                    <span>{s.ticket_hint}</span>
                    <button disabled={busy} onClick={() => props.onTicket!("suggestion")}>转工单</button>
                  </p>
                )}
                {detailOpen && (
                  <div className="sug-detail">
                    {s.reason && (
                      <p className="sug-reason">
                        <b>AI 的理由</b>
                        <span>{s.reason}</span>
                      </p>
                    )}
                    {s.products && s.products.length > 0 && (
                      <ProductLine s={s} busy={busy} onChange={(code) => run(() => setSuggestionProduct(s.id, [code]))} />
                    )}
                    <Knowledge s={s} />
                  </div>
                )}
                {props.alerts && props.alerts.length > 0 && (
                  <p className="inner-warn">
                    <b>仅内部</b>
                    <span>
                      客户档案：{props.alerts.join("；")}。回复前确认是否继续支持。这句不会写进回复。
                    </span>
                  </p>
                )}
                {s.note && <p className="note">备注：{s.note}</p>}
              </div>

              {/* AI 的一句话版本：同事常常只回一句，放在最前面，矮屏上不用往下翻 */}
              {shortText && (
                <>
                  <span className="sug-label">一句话</span>
                  <div className="sug-short">
                    <p className="ai-text">{shortText}</p>
                    <button disabled={busy} title="把这一句填进输入框（开头照样 @ 提问的客户），可以再改" onClick={() => applySuggestion(focus, true)}>
                      填入这句
                    </button>
                  </div>
                </>
              )}

              {/* 第三块：AI 总结的客户问题 */}
              <span className="sug-label">客户问题</span>
              <p
                className="sug-question"
                title={question ? `AI 结合前面的聊天补全的问题，再拿这句去查知识。客户原话：${focusLabel.text}` : undefined}
              >
                {question ?? focusLabel.text}
              </p>

              {/* 第四块：建议的回复 */}
              <span className={`sug-label ${s.content ? "at-box" : ""}`}>{shortText ? "完整回复" : "建议回复"}</span>
              {s.content ? (
                <div className={`sug-reply ${edited !== null ? "edited" : ""}`}>
                  <CopyButton text={replyText} label="复制" title="复制建议的文字（改过的复制改好的）" />
                  {focusAskers.length > 0 && (
                    <p className="ai-text ai-at">
                      {focusAskers.map((who) => (
                        <span key={who.name}>
                          <mark className="mention" title="采纳时会在开头 @ 这位客户，发出后对方会收到 @ 提醒">
                            @{who.name}
                          </mark>{" "}
                        </span>
                      ))}
                    </p>
                  )}
                  {/* 手机上在弹层里打字会被键盘挤住：这里只看，要改点「改一改」放到输入框里改 */}
                  {phone ? (
                    <p className="ai-text">{replyText}</p>
                  ) : (
                    <EditableReply
                      value={replyText}
                      onChange={(text) => setEdit({ id: s.id, base: s.content ?? "", text })}
                    />
                  )}
                  <p className="sug-edit-note">
                    {edited !== null ? "已改过，采纳时用改好的" : "可以直接点进来改字，不用 AI 重新写"}
                    {edited !== null && (
                      <button className="link" title="不要自己改的，回到 AI 写的原文" onClick={() => setEdit(null)}>
                        还原
                      </button>
                    )}
                  </p>
                  {s.images && s.images.length > 0 && (
                    <DocImages
                      images={s.images}
                      skipped={skipDocs}
                      onToggle={toggleDocImage}
                      onView={(img) => {
                        const list = s.images!.map((x) => ({ id: x.url, filename: x.section || x.doc_title, url: x.url }));
                        viewImage(list.find((x) => x.url === img.url)!, list);
                      }}
                    />
                  )}
                </div>
              ) : (
                <p className="sug-question muted">AI 没有写回复</p>
              )}
            </div>
          )}

          {!oneLine && (
            <div className="actions">
              {st === "failed" && (
                <button className="primary" disabled={busy} onClick={redo}>重新生成</button>
              )}
              {maybeNoReply && dismissButton(true)}
              {canAdopt && phone && (
                <span className="sheet-main">
                  {/* AI 自己都没把握的不给「直接发送」，先放到输入框里看过再发 */}
                  {canAutoSend && !maybeNoReply && verdict!.tone !== "warn" && (
                    <button className="primary" disabled={busy} onClick={() => applySuggestion(focus, false, true)}>
                      直接发送
                    </button>
                  )}
                  <button
                    className={canAutoSend && verdict!.tone !== "warn" ? "" : "primary"}
                    disabled={busy}
                    onClick={() => applySuggestion(focus)}
                  >
                    改一改
                  </button>
                </span>
              )}
              {canAdopt && !phone && (
                <button className={maybeNoReply ? "" : "primary"} disabled={busy} onClick={() => applySuggestion(focus)}>
                  采纳
                </button>
              )}
              <button
                className={`ai-chat-toggle ${chatOpen ? "on" : ""}`}
                aria-expanded={chatOpen}
                title={s.content ? "说说要怎么改，AI 按你的意思改写；不填直接换一版" : "说说你的方案或要点，AI 帮你写成发给客户的回复"}
                onClick={() => setChatOpen((v) => !v)}
              >
                {s.content ? (phone ? "让 AI 改" : "修改") : "告诉 AI 怎么写"}
              </button>
              {!maybeNoReply && !awaiting && dismissButton(false)}
              {awaiting && waiveButton()}
              {s.ticket ? (
                <button title="这一轮已经转成工单，点开看进度" onClick={() => props.onOpenTicket?.(s.ticket!.id)}>
                  已转工单 {s.ticket.number}
                </button>
              ) : (
                props.onTicket && (
                  <button disabled={busy} title="当场解决不了：AI 把这一轮整理成工单，有人负责、有时限跟进" onClick={() => props.onTicket!("conversation")}>
                    转工单
                  </button>
                )
              )}
            </div>
          )}
          {chatOpen && !oneLine && (
            <AiChat
              suggestion={s}
              onFill={fillFromChat}
              filledId={basis === "chat" ? filledChat : null}
              onFilled={setFilledChat}
              onPasteFiles={(list) => takeFiles(list, "chat")}
              onRegenerate={st === "ready" && s.content ? redo : undefined}
              notify={notify}
            />
          )}
        </div>
      )}

      {askWhy && (
        <div className="ask-why" role="group" aria-label="AI 建议为什么没用上">
          <span>没用 AI 建议，是因为：</span>
          {WHY.map((r) => (
            <button key={r} className="why-chip" onClick={() => tellWhy(r)}>
              {UNUSED_REASON_LABEL[r]}
            </button>
          ))}
          <button className="link ask-why-x" title="不选，收起" aria-label="不选，收起" onClick={() => setAskWhy(null)}>
            ×
          </button>
        </div>
      )}

      {linked && (
        <div className="reply-to">
          回复 {linkedLabel.who}：「{clip(linkedLabel.text, 30)}」
          <span className="muted">
            {text.trim() && replyKindOf(text) !== "answer" && replyKindOf(text) !== "ask"
              ? "（这句只算先接住：AI 建议留着，等你发正式答复）"
              : `（发出后${roundOf(linked).length > 1 ? "这几条" : "这条"}和之前没回的消息都记为已回复）`}
          </span>
          {askersToAt.map((asker) => (
            <button
              key={asker.name}
              className="at-asker"
              title={`在回复开头 @ ${asker.name}，对方会收到 @ 提醒`}
              onClick={() => {
                setPicked((prev) => ({ ...prev, [asker.name]: asker }));
                onType(`@${asker.name} ${text.replace(/^\s+/, "")}`);
                textInput.current?.focus();
              }}
            >
              @ {asker.name}
            </button>
          ))}
          <button
            className="link"
            onClick={() => {
              setLinked(null);
              setUnlinked(true);
            }}
            title="不关联这条消息"
          >
            ×
          </button>
        </div>
      )}

      {quote && (
        <div className="quote-to" title={QUOTE_NOTE[channel]}>
          <span className="quote-to-tag">引用</span>
          <span className="quote-to-text">
            <b>{quote.sender_name}</b>：{quote.summary}
          </span>
          <span className="quote-to-note">{QUOTE_NOTE[channel]}</span>
          <button className="link" onClick={() => setQuote(null)} title="不引用这条" aria-label="不引用这条">
            ×
          </button>
        </div>
      )}

      {files.length > 0 && (
        <div className="chips">
          {files.map((f) =>
            f.preview ? (
              // 图片：缩略图，点开看大图，右上角 × 删掉
              <span key={f.key} className={`thumb ${f.error ? "err" : ""}`} title={f.error ? (f.tooBig ? f.error : `上传失败：${f.error}`) : f.name}>
                <button
                  type="button"
                  className="thumb-img"
                  disabled={!f.att}
                  onClick={() => f.att && viewImage(f.att, readyImages)}
                  aria-label={f.att ? "点击查看大图" : f.name}
                >
                  <img src={f.preview} alt="" />
                </button>
                {!f.att && !f.error && <small className="thumb-state">上传中…</small>}
                {f.error && <small className="thumb-state err">{f.tooBig ? "太大发不了" : "上传失败"}</small>}
                <button type="button" className="thumb-x" aria-label="不发这张图" title="不发这张图" onClick={() => removeFile(f)}>
                  ×
                </button>
              </span>
            ) : (
              <span key={f.key} className={`chip ${f.error ? "err" : ""}`} title={f.error}>
                {f.att && isImage(f.att) ? (
                  <button type="button" className="chip-img" onClick={() => viewImage(f.att!, readyImages)} title="点击查看大图">
                    <img src={attachmentUrl(f.att.id)} alt="" />
                    {f.name}
                  </button>
                ) : (
                  <>
                    <FileIcon name={f.name} size={14} />
                    {f.name}
                  </>
                )}
                {f.att && <small>{formatSize(f.att.size)}</small>}
                {!f.att && !f.error && <small>上传中…{f.size && f.size > 5 * 1024 * 1024 ? ` ${formatSize(f.size)}，文件较大请稍等` : ""}</small>}
                {f.error && <small>{f.tooBig ? f.error : `上传失败：${f.error}`}</small>}
                <button className="link" title="不发这个文件" onClick={() => removeFile(f)}>×</button>
              </span>
            ),
          )}
        </div>
      )}

      <div className={`composer-input ${spans.length ? "has-mention" : ""}`} ref={inputBox}>
        {canMention && (
          <MentionBackdrop ref={backdrop} text={text} spans={spans} caretAt={menuOpen ? typing!.start : null} caretRef={caretMark} />
        )}
        {menuOpen && (
          <MentionMenu
            members={members}
            error={membersError}
            query={typing!.query}
            index={Math.min(menuIndex, Math.max(0, menuList.length - 1))}
            left={menuLeft}
            onPick={pickMember}
            onHover={setMenuIndex}
          />
        )}
      <textarea
        ref={textInput}
        value={text}
        placeholder={
          canAutoSend && phone
            ? "输入回复"
            : canAutoSend
            ? `输入回复，可以粘贴或拖入图片${channel === "popo" ? "" : "、文件"}。${sendKey === "enter" ? "Enter 发送，Shift+Enter 换行" : `${MOD}+Enter 发送`}`
            : `输入回复。${offline}，消息发不出去。${SEND_HELP}`
        }
        rows={phone ? 1 : Math.min(8, Math.max(3, text.split("\n").length + 1))}
        onChange={(e) => {
          onType(e.target.value);
          setCaret(e.target.selectionStart === e.target.selectionEnd ? e.target.selectionStart : -1);
        }}
        onSelect={syncCaret}
        onBlur={() => setCaret(-1)}
        onFocus={syncCaret}
        onScroll={(e) => {
          if (backdrop.current) backdrop.current.scrollTop = e.currentTarget.scrollTop;
        }}
        onPaste={(e) => {
          const list = clipboardFiles(e.clipboardData);
          if (!list.length) return; // 文字照常粘
          e.preventDefault();
          takeFiles(list, "input");
        }}
        onKeyDown={onKeyDown}
      />
      </div>

      {alt && (
        <div className="confirm-send alt">
          <span>
            {reasonOf(alt.message)}
            要改用「<b>{alt.label}</b>」把{what}发到「<b>{groupName}</b>」吗？
            <small className="confirm-warn">这个号不是你们组的，客户会看到由它回复。</small>
          </span>
          <button className="primary" disabled={busy} onClick={() => send(alt.agentId)}>改用它发送</button>
          <button disabled={busy} onClick={() => setAlt(null)}>取消</button>
        </div>
      )}
      {atDup.length > 0 && (
        <p className="composer-warn">
          群里不止一个人叫「{atDup.join("」「")}」，而且来源一样，发送电脑分不清时会按普通文字发出，对方收不到 @ 提醒。
        </p>
      )}

      <div className="composer-bar">
        <input
          ref={fileInput}
          type="file"
          multiple
          hidden
          onChange={(e) => {
            if (e.target.files) addFiles(e.target.files);
            e.target.value = "";
          }}
        />
        <button
          className="tool"
          disabled={!canAutoSend || files.length >= MAX_FILES}
          title={canAutoSend ? `添加图片${channel === "popo" ? "" : "或文件"}，也可以直接 ${MOD}+V 粘贴截图、拖进来` : `${offline}，暂时不能发图片和文件`}
          onClick={() => fileInput.current?.click()}
        >
          {phone ? "📎" : "📎 图片 / 文件"}
        </button>
        {canMention && (
          <button className="tool" title="@ 群里的人，对方会收到 @ 提醒（输入框里打 @ 也可以）" onClick={startMention}>
            {phone ? "@" : "@ 群成员"}
          </button>
        )}
        <div className="emoji-pick" ref={emojiBox}>
          {/* 只放一个表情图标，不占「由哪个号发」的地方 */}
          <button
            className="tool emoji-btn"
            title="插入表情，和文字一起发出"
            aria-label="表情"
            aria-haspopup="menu"
            aria-expanded={emojiOpen}
            onClick={() => setEmojiOpen((v) => !v)}
          >
            😊
          </button>
          {emojiOpen && (
            <div className="emoji-menu" role="menu" aria-label="表情">
              {EMOJIS.map(([emoji, name]) => (
                <button key={emoji} role="menuitem" title={name} aria-label={name} onClick={() => insertEmoji(emoji)}>
                  {emoji}
                </button>
              ))}
            </div>
          )}
        </div>
        {/* 由哪个号发：占住中间剩下的地方，放不下就省略，不把按钮挤到下一行 */}
        {route && route.accounts.length > 1 ? (
          <RouteChip route={route} admin={!!props.admin && !props.single} busy={busy} onPick={pickPrimary} single={props.single} />
        ) : (
          <span className="spacer" />
        )}
        {(text || files.length > 0) && (
          <button className="plain" disabled={busy} onClick={reset}>清空</button>
        )}
        {!canAutoSend && (
          <button className="plain" disabled={busy || !text.trim()} onClick={copyOnly}>
            复制文字
          </button>
        )}
        {canAutoSend && (
          <div className="send-split" ref={keyMenuBox}>
            <button
              className="primary"
              disabled={busy || !canSend || !!alt}
              title={
                quoteNeedsText ? "引用回复要写几句文字" : groupName || direct ? undefined : "还不知道这个群的名字，无法自动发送"
              }
              onClick={submit}
            >
              {uploading ? "上传中…" : "发送"}
            </button>
            <button
              className={`primary caret ${busy || !canSend || alt ? "dim" : ""}`}
              aria-label="选择发送快捷键"
              aria-haspopup="menu"
              aria-expanded={keyMenu}
              title="选择发送快捷键"
              onClick={() => setKeyMenu((v) => !v)}
            >
              <svg viewBox="0 0 12 12" width="12" height="12" aria-hidden="true">
                <path d="M3 4.5 6 7.5 9 4.5" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" />
              </svg>
            </button>
            {keyMenu && (
              <div className="send-menu" role="menu">
                {SEND_KEYS.map((k) => (
                  <button
                    key={k.key}
                    role="menuitemradio"
                    aria-checked={sendKey === k.key}
                    className={sendKey === k.key ? "on" : ""}
                    onClick={() => pickSendKey(k.key)}
                  >
                    {k.label}
                  </button>
                ))}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}


/** 回复里能插的表情：都是单个字符的常用表情（不带变体符号），企业微信、钉钉、飞书都按文字原样发出 */
const EMOJIS: [string, string][] = [
  ["😊", "微笑"], ["😄", "开心"], ["🙂", "淡定"], ["😂", "笑哭"], ["😅", "尴尬"], ["🤔", "想想"], ["😮", "惊讶"], ["😭", "大哭"],
  ["👍", "赞"], ["👌", "好的"], ["🙏", "谢谢 / 拜托"], ["👏", "鼓掌"], ["💪", "加油"], ["🤝", "合作愉快"], ["✅", "搞定"], ["🎉", "庆祝"],
  ["🌹", "玫瑰"], ["💗", "爱心"], ["☕", "喝杯茶"], ["🌞", "早上好"], ["🌙", "晚安"], ["⏰", "稍等"], ["🚀", "马上"], ["💯", "满分"],
];

/** 「客服电脑1（BI技术支持）」里的号名，没有号名就用电脑名 */
const accountOf = (label: string) => label.match(/（(.+)）$/)?.[1] ?? label;

/** 输入框下方：这个群由哪个号发。几个号都在群里时鼠标停上去能看到全部；管理员可以改主号。 */
function RouteChip({ route, admin, busy, onPick, single }: {
  route: SendRoute;
  admin: boolean;
  busy: boolean;
  onPick: (agentId: string | null) => void;
  /** 单聊只能由那一个号发 */
  single?: SingleChat | null;
}) {
  if (single) {
    const tip = route.agent
      ? `单聊只能由「${single.account_name}」回复，它登录在 ${route.agent.label}`
      : route.message ?? `单聊只能由「${single.account_name}」回复`;
    return (
      <span className={`send-route ${route.agent ? "" : "off"}`} title={tip}>
        {route.agent ? <>由 <b>{single.account_name}</b> 发</> : `「${single.account_name}」现在发不了`}
      </span>
    );
  }
  const inGroup = route.accounts.filter((a) => a.member === true);
  const unsure = route.accounts.filter((a) => a.member === null).length;
  const tip = [
    route.team_name ? `按处理这个群的「${route.team_name}」选号。` : "",
    inGroup.length
      ? `这个群里发消息用的企业微信：${inGroup
          .map((a) => `${a.label}${a.team_name ? `（${a.team_name}）` : ""}${a.ready ? "" : " 没连上"}`)
          .join("、")}`
      : "",
    unsure ? `另有 ${unsure} 个号还不确定在不在这个群里` : "",
  ].filter(Boolean).join("\n");
  // 管理员可选的主号：这个组里、可能在群里的号
  const sameTeam = route.accounts.filter((a) => a.member !== false && a.team_id === route.team_id);
  return (
    <span className={`send-route ${route.agent ? "" : "off"}`} title={[route.agent ? `由 ${route.agent.label} 发` : route.message, tip].filter(Boolean).join("\n")}>
      {route.agent ? <>由 <b>{accountOf(route.agent.label)}</b> 发</> : route.confirm ? `${route.team_name ?? "本组"}的企业微信没连上` : inGroup.length ? "群里的企业微信都没连上" : "没有能发这个群的企业微信"}
      {admin && sameTeam.length > 1 && (
        <select
          aria-label="这个群的主发送号"
          title="管理员：这个群、这个组以后固定由哪个号发"
          value=""
          disabled={busy}
          onChange={(e) => onPick(e.target.value === "auto" ? null : e.target.value)}
        >
          <option value="">换主号…</option>
          <option value="auto">自动（最近在群里回复过的号）</option>
          {sameTeam.map((a) => (
            <option key={a.agent_id} value={a.agent_id}>
              {a.label}
              {a.primary ? "（现在的主号）" : ""}
            </option>
          ))}
        </select>
      )}
    </span>
  );
}

const PRODUCT_SOURCE: Record<string, string> = {
  manual: "管理员给这个群指定的",
  group: "按群名",
  ai: "AI 按这一轮内容判断",
  all: "AI 判断不出，几个产品一起查",
};

/** 建议卡：这条建议查的是哪个产品的知识、怎么定的；查错了可以改，改完按新产品重新生成。 */
function ProductLine({ s, busy, onChange }: { s: Suggestion; busy: boolean; onChange: (code: ProductCode) => void }) {
  const codes = s.products ?? [];
  const how =
    s.product_source === "override"
      ? `${s.product_corrected_by ?? "技术支持"}改的`
      : PRODUCT_SOURCE[s.product_source ?? ""] ?? "";
  const reason = s.product_source === "ai" && s.product_reason ? `：${s.product_reason}` : "";
  const editable = s.status === "ready" || s.status === "failed";
  return (
    <p className="ai-product" title="去售后数字人哪个产品的知识库查资料。查错了就改，改完按新产品重新生成这条建议">
      <b>查的知识</b>
      <span className="ai-product-name">{productLabel(codes)}</span>
      <span className="ai-product-how">
        {how}
        {reason}
      </span>
      {editable && (
        <select
          aria-label="改成别的产品"
          value=""
          disabled={busy}
          onChange={(e) => e.target.value && onChange(e.target.value as ProductCode)}
        >
          <option value="">改成…</option>
          {PRODUCT_CODES.filter((c) => !(codes.length === 1 && codes[0] === c)).map((c) => (
            <option key={c} value={c}>
              {PRODUCT_LABEL[c]}
            </option>
          ))}
        </select>
      )}
    </p>
  );
}


/**
 * 建议卡：依据文档里的截图（和售后数字人一样配图），默认随回复一起发出，不要的点「不发这张」。
 * 点图在当前页面的浮窗里看大图。截图不会交给 AI。
 */
function DocImages({ images, skipped, onToggle, onView }: {
  images: DocImage[];
  skipped: Set<string>;
  onToggle: (img: DocImage) => void;
  onView: (img: DocImage) => void;
}) {
  const kept = images.filter((img) => !skipped.has(img.url)).length;
  return (
    <div className="doc-images">
      <p className="doc-images-head">
        文档截图 · {kept ? `${kept} 张会随回复一起发出，不要的点「不发这张」` : "都不发，要发的点「发这张」"}
      </p>
      <div className="doc-images-row">
        {images.map((img) => {
          const skip = skipped.has(img.url);
          return (
            <figure key={img.url} className={`doc-image ${skip ? "skipped" : ""}`}>
              <button type="button" className="doc-image-view" title="点击查看大图" onClick={() => onView(img)}>
                <img src={img.url} alt={img.section || img.doc_title} loading="lazy" referrerPolicy="no-referrer" />
                {!skip && <span className="doc-image-on" aria-label="会随回复发出">✓</span>}
              </button>
              <figcaption title={`${img.ref} ${img.doc_title}${img.section ? ` · ${img.section}` : ""}`}>
                {img.section || img.doc_title}
              </figcaption>
              <button type="button" className="link" onClick={() => onToggle(img)}>
                {skip ? "发这张" : "不发这张"}
              </button>
            </figure>
          );
        })}
      </div>
    </div>
  );
}


/** 建议回复正文：看着和普通文字一样，点进去就能直接改几个字，不用 AI 重新生成；高度跟着内容走 */
function EditableReply({ value, onChange }: { value: string; onChange: (text: string) => void }) {
  const ref = useRef<HTMLTextAreaElement>(null);
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${el.scrollHeight + el.offsetHeight - el.clientHeight}px`; // 加上上下边框，最后一行不被切
  }, [value]);
  return (
    <textarea
      ref={ref}
      className="ai-text ai-edit"
      value={value}
      rows={1}
      spellCheck={false}
      aria-label="建议回复，可以直接改"
      title="可以直接改字，改完点「采纳」带进输入框"
      onChange={(e) => onChange(e.target.value)}
    />
  );
}
