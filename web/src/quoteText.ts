import type { Message, QuoteBrief } from "./api";

/** 群里的一条引用回复：引用了谁（认不出名字时为 null）的哪句话，以及回复本身 */
export interface ParsedQuote {
  who: string | null;
  quoted: string;
  reply: string;
}

// 分隔线：微信、企业微信电脑端是一串「- 」，企业微信手机端是「------」
const DIVIDER = /^[ \t]*(?:-[ \t]*){6,}$/;
const MOBILE_HEAD = /^这是一条引用\/回复消息[：:]\s*/;

/** 引用的那段：认得出的三种格式返回 { who, quoted }，认不出返回 null（不当引用显示） */
function parseHead(head: string): { who: string | null; quoted: string } | null {
  const text = head.trim();
  // 微信用户：「名字：原话」
  const wechat = /^「([^：:\n「」]{1,40})[：:]([\s\S]*)」$/.exec(text);
  if (wechat) return { who: wechat[1].trim(), quoted: wechat[2].trim() };
  // 企业微信电脑端：回复: 原话（不带名字）
  const pc = /^回复[：:]\s?([\s\S]+)$/.exec(text);
  if (pc) return { who: null, quoted: pc[1].trim() };
  // 企业微信手机端：这是一条引用/回复消息：\n"名字：\n原话"
  if (MOBILE_HEAD.test(text)) {
    const body = text.replace(MOBILE_HEAD, "").replace(/^["“]/, "").replace(/["”]$/, "");
    const named = /^([^：:\n]{1,40})[：:]\n([\s\S]*)$/.exec(body);
    return named ? { who: named[1].trim(), quoted: named[2].trim() } : { who: null, quoted: body.trim() };
  }
  return null;
}

/**
 * 认出群里的引用回复（企业微信会话存档里只有文字，引用是拼在前面的）。
 * 引用套引用时按最后一条分隔线拆：前面是被引用的话（它自己若也是引用回复，只取它的回复部分），后面是回复。
 */
export function parseQuote(content: string): ParsedQuote | null {
  const lines = content.replace(/\r\n?/g, "\n").split("\n");
  for (let i = lines.length - 1; i > 0; i--) {
    if (!DIVIDER.test(lines[i])) continue;
    const head = parseHead(lines.slice(0, i).join("\n"));
    const reply = lines.slice(i + 1).join("\n").trim();
    if (!head || !reply) return null;
    const inner = parseQuote(head.quoted);
    return { who: head.who, quoted: inner ? inner.reply : head.quoted, reply };
  }
  return null;
}

/**
 * 消息自己说的话：引用回复只取回复部分。企业微信手机端的引用回复有时没有分隔线、也没有被引用的原话，
 * 「这是一条引用/回复消息：」下面直接就是回复，去掉这一行；回复没有字（如表情）的写「[消息]」。
 */
export function ownText(content: string): string {
  const q = parseQuote(content);
  if (q) return q.reply;
  return MOBILE_HEAD.test(content) ? content.replace(MOBILE_HEAD, "") || "[消息]" : content;
}

const squash = (text: string) => text.replace(/\s+/g, "");

/**
 * 在已加载的聊天记录里找被引用的那条：按原话对（太长的只比开头），取最近的一条。
 * 认得出名字的先找名字也对得上的；引用里的名字（微信昵称）和群里显示的名字不一样时，再只按原话找。
 */
export function findQuoted(messages: Message[], q: { who: string | null; quoted: string }, before?: string): Message | null {
  const want = squash(q.quoted).replace(/…$/, "");
  if (!want) return null;
  const head = want.slice(0, 40);
  const sameWho = (m: Message) =>
    !q.who || !m.sender_name || m.sender_name.includes(q.who) || q.who.includes(m.sender_name);
  let found: Message | null = null;
  let byText: Message | null = null;
  for (const m of messages) {
    if (before && m.sent_at > before) break;
    if (m.msg_type !== "text" || m.recalled_at) continue;
    const text = squash(ownText(m.content));
    if (text !== want && !(want.length >= 6 && text.startsWith(head))) continue;
    byText = m;
    if (sameWho(m)) found = m;
  }
  return found ?? byText;
}

const MEDIA_KINDS: [string, Message["msg_type"]][] = [["[图片]", "image"], ["[视频]", "video"], ["[文件]", "file"]];
/** 引用的是图片、视频、文件时是哪一种：企业微信只给「[图片]」这样的字，不带是哪一条 */
export function quotedMediaKind(quoted: string): Message["msg_type"] | null {
  const text = quoted.trim();
  return MEDIA_KINDS.find(([tag]) => text.startsWith(tag))?.[1] ?? null;
}

const LOOK_BACK = 7 * 24 * 3600 * 1000;
/**
 * 引用的是图片、视频、文件（泡泡 #81 陆宣任）：企业微信会话存档里引用只有「CJQ：[图片]」，不说是哪一张。
 * 在这个人（认不出名字时不限人）引用前 7 天内发的同类消息里找（泡泡 #88 王博：周五发的图、周一早上才引用），
 * 最近的在前，最多 limit 条；文件带了文件名的按文件名对。只有一条时多半就是它；有几条时都可能，
 * 不能只挑最近的（泡泡 #90 宋奔：引用的是三天前那张，页面显示成了当天那张）。
 */
export function findQuotedMedia(messages: Message[], q: { who: string | null; quoted: string }, before?: string, limit = 3): Message[] {
  const kind = quotedMediaKind(q.quoted);
  if (!kind) return [];
  const name = kind === "file" ? q.quoted.trim().replace(/^\[文件\]\s*/, "") : "";
  const sameWho = (m: Message) =>
    !q.who || !m.sender_name || m.sender_name.includes(q.who) || q.who.includes(m.sender_name);
  const end = before ? Date.parse(before) : Infinity;
  const found: Message[] = [];
  for (let i = messages.length - 1; i >= 0 && found.length < limit; i--) {
    const m = messages[i];
    const at = Date.parse(m.sent_at);
    if (at > end) continue;
    if (Number.isFinite(end) && end - at > LOOK_BACK) break;
    if (m.msg_type !== kind || m.recalled_at || !sameWho(m)) continue;
    if (name && !(m.attachment?.filename ?? m.content).includes(name)) continue;
    found.push(m);
  }
  return found;
}

/** 一条消息的一句话摘要（和后台给的引用摘要一个口径） */
export function summaryOf(m: Message, limit = 30): string {
  let text: string;
  if (m.msg_type === "text") {
    text = ownText(m.content).replace(/\s+/g, " ").trim();
  } else if (m.msg_type === "file") text = `[文件] ${m.attachment?.filename ?? m.content.replace(/^\[文件\]\s*/, "")}`;
  else if (m.msg_type === "image") text = "[图片]";
  else if (m.msg_type === "video") text = "[视频]";
  else text = m.content.trim() || "[消息]";
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
}

/** 点「引用」时，输入框上方显示的那条 */
export function briefOf(m: Message, who: string): QuoteBrief {
  return { message_id: m.id, sender_name: who, summary: summaryOf(m), msg_type: m.msg_type };
}
