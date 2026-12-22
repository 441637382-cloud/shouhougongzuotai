// 每周盲评：从上一周 AI 写了建议、我方也正式答复过的提问里抽 50 条，按产品线分给同组的同事（不给当时回这条的人）判断 AI 建议对不对；
// 分错组的评的人可以转给另一组（泡泡 #86）。
// 评的人看不到同事实际怎么回的、谁回的、有没有采纳，只看客户问了什么和 AI 写了什么（后台 app/api/blind.py）
import { call, post } from "../api";

export type BlindVerdict = "send" | "tweak" | "partial" | "wrong" | "unsure";
export type BlindLine = "bi" | "ed";
export const LINES: { key: BlindLine; label: string }[] = [
  { key: "bi", label: "BI 组" },
  { key: "ed", label: "中台组" },
];

export const VERDICTS: { key: BlindVerdict; label: string; hint: string }[] = [
  { key: "send", label: "能直接发", hint: "换我也这么回，一个字不用改" },
  { key: "tweak", label: "改几个字能发", hint: "意思对，口吻、称呼、长短要调一调" },
  { key: "partial", label: "方向对但缺内容", hint: "没答错，但关键的一步或结论没给到" },
  { key: "wrong", label: "答错了", hint: "结论、做法不对，或者不该这么说" },
  { key: "unsure", label: "信息不够，判断不了", hint: "缺上下文或我不熟这块，不算进统计" },
];

export interface BlindItem {
  id: string;
  week: string;
  /** 产品线：有数 / 知数 / 数据中台 / 几个都有 */
  product: string | null;
  /** 按哪组分的：bi 给 BI 组、ed 给中台组；认不出为空 */
  line: BlindLine | null;
  /** 客户这一轮问的（原话） */
  question: string;
  /** 前面几条聊天，说话人只写「客户」「我方」 */
  history: { who: string; text: string }[];
  ai_reply: string | null;
  short_reply: string | null;
  /** AI 引用的资料标题 */
  references: string[];
  verdict: BlindVerdict | null;
  note: string | null;
}

export interface BlindWeek {
  week: string;
  total: number;
  judged: number;
  send: number;
  tweak: number;
  partial: number;
  wrong: number;
  unsure: number;
  /** AI 真不会：(缺内容 + 答错) ÷ (评了的 − 看不出来) */
  ai_cannot_rate: number | null;
  /** 同一批提问里，实际被采纳的比例（对照） */
  adopted_rate?: number | null;
}

export interface BlindSummary {
  weeks: BlindWeek[];
  /** 最近一周按产品线 */
  products?: (BlindWeek & { key: string; label: string })[];
}

/** 后台给的原样：只给还没评的；人名、群名已换成 [已隐藏]，group_name 是产品线名 */
interface RawBlindItem {
  id: string;
  week: string;
  group_name: string | null;
  line: BlindLine | null;
  products: string[];
  customer_text: string;
  history: { role: string; content: string }[];
  content: string | null;
  short_reply: string | null;
  knowledge_titles: string[];
}

export const fetchMyBlind = () =>
  call<RawBlindItem[]>("/api/blind/mine").then((rows) =>
    rows.map(
      (r): BlindItem => ({
        id: r.id,
        week: r.week,
        product: r.group_name,
        line: r.line ?? null,
        question: r.customer_text,
        history: r.history.map((h) => ({ who: h.role, text: h.content })),
        ai_reply: r.content,
        short_reply: r.short_reply,
        references: r.knowledge_titles ?? [],
        verdict: null,
        note: null,
      }),
    ),
  );
export const judgeBlind = (id: string, verdict: BlindVerdict, note: string | null) =>
  post<{ id: string; verdict: BlindVerdict; note: string | null; judged_at: string }>(`/api/blind/${id}`, { verdict, note });
/** 分错组了：转给另一组里活最少的同事，返回转给了谁 */
export const moveBlind = (id: string, line: BlindLine) =>
  post<{ id: string; reviewer: string; line: BlindLine }>(`/api/blind/${id}/move`, { line });
export const fetchBlindSummary = (weeks = 8) => call<BlindSummary>(`/api/blind/summary?weeks=${weeks}`);
/** 管理员补抽这周一的一批（周一 9 点后台没抽到时用）；这周已经抽过返回 count 0 */
export const sampleBlind = () => post<{ week: string; count: number }>("/api/blind/sample", {});
