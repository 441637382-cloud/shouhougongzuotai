import type { Attachment, Channel, Member, QuoteBrief } from "./api";

/**
 * 输入框里没发出去的内容（草稿），按群记在这台电脑的浏览器里。
 *
 * 12-09 姜瑜反馈：在一个群里打了一半的字，切到别的群再切回来就没了。现在和企业微信一样：
 * 切走再回来、页面刷新（包括上了新版自动刷新）、关了浏览器再开，打了一半的字、引用、选好的 @、
 * 已经传好的图片和文件都还在；发出去后清掉。群列表里没打开的群有草稿时显示「[草稿]」。
 * 退出登录时全部清掉；登录过期后换了人登录也清掉（按登录的人认），免得同一台电脑换人后看到上一个人的草稿。
 * 放了 7 天没动的自动丢掉。
 */
export interface DraftFile {
  name: string;
  att: Attachment;
  /** 建议卡上带的文档截图：原图地址（和输入框里的一样，用来认出是哪张） */
  from?: string;
  /** 缩略图地址（只留文档截图的原图地址；粘贴截图的本地预览刷新后就没了，改用附件地址显示） */
  preview?: string;
}

export interface Draft {
  text: string;
  quote: QuoteBrief | null;
  picked: Record<string, Member>;
  files: DraftFile[];
  /** 点了 ×，自己打的字不关联到客户消息 */
  unlinked: boolean;
  /** 最后改的时间（毫秒） */
  at: number;
}

const PREFIX = "workbench-draft:";
const KEEP_MS = 7 * 24 * 3600_000;

const keyOf = (channel: Channel, groupId: string) => `${PREFIX}${channel}:${groupId}`;

const empty = (d: Omit<Draft, "at">) => !d.text.trim() && !d.quote && d.files.length === 0;

function read(key: string): Draft | null {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return null;
    const d = JSON.parse(raw) as Draft;
    if (typeof d?.text !== "string" || typeof d.at !== "number" || Date.now() - d.at > KEEP_MS) {
      localStorage.removeItem(key);
      return null;
    }
    return { ...d, quote: d.quote ?? null, picked: d.picked ?? {}, files: Array.isArray(d.files) ? d.files : [], unlinked: !!d.unlinked };
  } catch {
    return null;
  }
}

export function loadDraft(channel: Channel, groupId: string): Draft | null {
  return read(keyOf(channel, groupId));
}

/** 记下这个群输入框里的内容；什么都没有了就删掉 */
export function saveDraft(channel: Channel, groupId: string, d: Omit<Draft, "at">): void {
  const key = keyOf(channel, groupId);
  try {
    if (empty(d)) localStorage.removeItem(key);
    else localStorage.setItem(key, JSON.stringify({ ...d, at: Date.now() }));
  } catch {
    // 浏览器不让存（隐私模式、存满了）：只是切回来时没有草稿，不影响发消息
  }
}

/** 发出去了：删掉这个群的草稿 */
export function clearDraft(channel: Channel, groupId: string): void {
  try {
    localStorage.removeItem(keyOf(channel, groupId));
  } catch {
    // 删不了就算了
  }
}

/** 群列表用：各群草稿的文字（「渠道:群」→ 文字；只有引用或附件、没打字的显示「图片/文件」） */
export function allDrafts(): Map<string, string> {
  const out = new Map<string, string>();
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i);
      if (!key?.startsWith(PREFIX)) continue;
      const d = read(key);
      if (!d) continue;
      const text = d.text.trim() || (d.files.length ? `[${d.files.length} 个图片或文件]` : "[引用]");
      out.set(key.slice(PREFIX.length), text);
    }
  } catch {
    // 读不了就不显示
  }
  return out;
}

const OWNER_KEY = "workbench-draft-owner";

/**
 * 登录后（含打开页面时已登录）调用：这台电脑上的草稿是别人留下的（登录过期后换了人登录），全部清掉。
 * 还没记过是谁的（这项上线前留下的）算当前登录的人的。
 */
export function claimDrafts(userId: string): void {
  try {
    const owner = localStorage.getItem(OWNER_KEY);
    if (owner === userId) return;
    if (owner !== null) clearAllDrafts();
    localStorage.setItem(OWNER_KEY, userId);
  } catch {
    // 浏览器不让存：草稿本来也存不下
  }
}

/** 退出登录：清掉这台电脑上所有群的草稿 */
export function clearAllDrafts(): void {
  try {
    const keys: string[] = [];
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i);
      if (key?.startsWith(PREFIX)) keys.push(key);
    }
    keys.forEach((k) => localStorage.removeItem(k));
  } catch {
    // 清不了就算了
  }
}
