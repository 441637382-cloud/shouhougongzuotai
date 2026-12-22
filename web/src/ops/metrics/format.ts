// 运营指标页的数字、时长、日期写法
import { addDays } from "../data";

export const n = (v: number | null | undefined) => (v === null || v === undefined ? "—" : v.toLocaleString("zh-CN"));

export function pct(v: number | null | undefined) {
  if (v === null || v === undefined) return "—";
  const r = Math.round(v * 100);
  // 99.5% 四舍五入成 100% 会和旁边的「失败 5」对不上；不到 1% 也别显示成 0%
  if (r === 100 && v < 1) return `${Math.floor(v * 1000) / 10}%`;
  if (r === 0 && v > 0) return "不到 1%";
  return `${r}%`;
}

/** 秒数写成看得懂的时长：45 秒、12 分钟、3.5 小时、2.1 天 */
export function dur(s: number | null | undefined) {
  if (s === null || s === undefined) return "—";
  if (s < 60) return `${Math.round(s)} 秒`;
  if (s < 3600) return `${Math.round(s / 60)} 分钟`;
  if (s < 86400) return `${(s / 3600).toFixed(s < 36000 ? 1 : 0)} 小时`;
  return `${(s / 86400).toFixed(1)} 天`;
}

/** 登记的工时（分钟）写成「30 分钟」「2 小时」「1.5 小时」 */
export const workTime = (m: number) => (m < 60 ? `${m} 分钟` : `${Math.round(m / 6) / 10} 小时`);

export const slash = (d: string) => d.replace(/-/g, "/");
export const md = (d: string) => `${Number(d.slice(5, 7))}/${Number(d.slice(8, 10))}`;
const WEEK = "日一二三四五六";
export const weekday = (d: string) => `周${WEEK[new Date(d + "T00:00:00Z").getUTCDay()]}`;

/** 北京时间的 月-日 时:分 */
export function clock(iso: string | null | undefined) {
  if (!iso) return "—";
  const t = new Date(iso);
  const p = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hour12: false }).formatToParts(t);
  const get = (k: string) => p.find((x) => x.type === k)?.value ?? "";
  return `${get("month")}-${get("day")} ${get("hour")}:${get("minute")}`;
}

/** 和上期比：数量说涨跌百分比，比例说差几个百分点；lowerBetter 的指标（时长、超时）降了算好 */
export function change(value: number | null, prev: number | null, kind: "count" | "rate" | "time", lowerBetter = false) {
  if (value === null || prev === null) return null;
  let text: string;
  let diff: number;
  if (kind === "rate") {
    diff = Math.round((value - prev) * 100);
    if (diff === 0) return { text: "和上期持平", tone: "" };
    text = `${diff > 0 ? "高" : "低"} ${Math.abs(diff)} 个百分点`;
  } else {
    if (prev === 0) return value === 0 ? { text: "和上期持平", tone: "" } : { text: "上期为 0", tone: "" };
    diff = Math.round(((value - prev) / prev) * 100);
    if (diff === 0) return { text: "和上期持平", tone: "" };
    text = `${diff > 0 ? "多" : "少"} ${Math.abs(diff)}%`;
    if (kind === "time") text = `${diff > 0 ? "慢" : "快"} ${Math.abs(diff)}%`;
  }
  const good = lowerBetter ? diff < 0 : diff > 0;
  return { text: `比上期${text}`, tone: good ? "ops-up" : "ops-down" };
}

export type Period = "week" | "month30" | "thisMonth" | "lastMonth" | "quarter" | "custom";
export const PERIODS: [Period, string][] = [
  ["week", "近 7 天（不含今天）"],
  ["month30", "近 30 天（不含今天）"],
  ["thisMonth", "本月"],
  ["lastMonth", "上个月"],
  ["quarter", "近 90 天（不含今天）"],
  ["custom", "自定义"],
];

export function periodRange(p: Period, today: string): { start: string; end: string } | null {
  const yesterday = addDays(today, -1);
  if (p === "week") return { start: addDays(today, -7), end: yesterday };
  if (p === "month30") return { start: addDays(today, -30), end: yesterday };
  if (p === "quarter") return { start: addDays(today, -90), end: yesterday };
  if (p === "thisMonth") return { start: today.slice(0, 8) + "01", end: today };
  if (p === "lastMonth") {
    const first = today.slice(0, 8) + "01";
    const last = addDays(first, -1);
    return { start: last.slice(0, 8) + "01", end: last };
  }
  return null;
}
