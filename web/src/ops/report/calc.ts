// 维保报告的数字口径：技术支持工时按「问题类别 × 标准工时」折算，指标卡的默认写法。
import { dur, n, pct } from "../metrics/format";
import type { ReportContent, ReportData } from "./api";

/** 一个人天按 8 小时算 */
export const DAY_HOURS = 8;
/** 标准里没有的类别按这个算（和后台 report.FALLBACK_HOURS 一致） */
export const FALLBACK_HOURS = 0.5;

const round1 = (v: number) => Math.round(v * 10) / 10;
export const hoursText = (v: number) => n(v >= 100 ? Math.round(v) : round1(v));

export function supportHours(data: ReportData, standards: ReportContent["standards"]) {
  const of = new Map(standards.map((s) => [s.category, s.hours]));
  const other = of.get("其他") ?? FALLBACK_HOURS;
  // 运维任务里已经登记了实际工时的问题不再折算，免得同一件事算两遍
  const linked = new Map((data.issues.task_linked ?? []).map((c) => [c.key, c.count]));
  return data.issues.by_category.reduce((sum, c) => sum + (c.count - (linked.get(c.key) ?? 0)) * (of.get(c.key) ?? other), 0);
}

export interface Effort {
  support: number;
  ops: number;
  total: number;
  days: number;
}

export function effort(data: ReportData, content: ReportContent): Effort {
  const support = supportHours(data, content.standards);
  const ops = data.ops.hours;
  const total = support + ops;
  return { support, ops, total, days: total / DAY_HOURS };
}

export interface Kpi {
  key: string;
  label: string;
  value: string;
  note: string;
  /** 没有数据的指标不能显示 */
  available: boolean;
}

/** 概览里的指标卡，顺序就是报告里的顺序 */
export function kpis(data: ReportData, content: ReportContent): Kpi[] {
  const i = data.issues;
  const e = effort(data, content);
  const tasks = data.ops.by_type.reduce((s, t) => s + t.count, 0);
  const latest = [...data.ops.upgrades].sort((a, b) => b.date.localeCompare(a.date))[0];
  const done = i.resolved + i.partial;
  const known = i.total - (i.unknown ?? 0); // 工时填报没登记解决情况，不算进比例
  const list: Kpi[] = [
    { key: "issues", label: "受理并处理问题", value: `${n(i.total)} 项`, note: data.groups.length ? `通过 ${data.groups.length} 个服务群受理` : "", available: i.total > 0 },
    { key: "hours", label: "累计投入工时", value: `约 ${hoursText(e.total)} 小时`, note: `约 ${n(Math.round(e.days))} 人天`, available: e.total > 0 },
    { key: "first_response", label: "首次响应（中位数）", value: dur(i.first_response_median),
      note: i.first_response_count ? `${pct(i.first_response_within_10min / i.first_response_count)} 的问题 10 分钟内响应` : "", available: i.first_response_median !== null },
    { key: "ops_tasks", label: "运维保障任务", value: `${n(tasks)} 项`, note: data.ops.hours ? `运维实际投入 ${hoursText(data.ops.hours)} 小时` : "", available: tasks > 0 },
    { key: "upgrades", label: "版本升级", value: `${n(data.ops.upgrades.length)} 次`, note: latest ? `最近升级至 ${latest.to_version}` : "", available: data.ops.upgrades.length > 0 },
    { key: "proactive", label: "主动服务与隐患排查", value: `${n(data.ops.proactive.length)} 项`, note: "客户未提出、我方主动发起", available: data.ops.proactive.length > 0 },
    { key: "resolve", label: "已解决或已给出方案", value: known ? pct(done / known) : "—", note: `共 ${n(done)} 项`, available: known > 0 },
    { key: "positive", label: "客户认可", value: `${n(i.positive_feedback)} 次`, note: "沟通中客户明确表示认可、感谢", available: i.positive_feedback > 0 },
    { key: "team", label: "服务团队", value: `${n(i.handlers)} 人`, note: "技术支持、运维、研发协同", available: i.handlers > 0 },
  ];
  return list.map((k) => {
    const o = content.kpi_text[k.key];
    return { ...k, value: o?.value || k.value, note: o?.note ?? k.note };
  });
}

export const SECTIONS: [string, string][] = [
  ["overview", "一、服务概览"],
  ["analysis", "二、服务内容分析"],
  ["ops", "三、运维保障工作"],
  ["highlights", "四、重点服务事项"],
  ["proactive", "五、主动服务与隐患排查"],
  ["suggestions", "六、下一年度服务建议"],
];

export const isHidden = (content: ReportContent, key: string) => content.hidden.includes(key);
export const sectionKey = (s: string) => `section:${s}`;

/** 章节编号随隐藏的章节顺延，客户看到的总是一、二、三… */
export function sectionTitles(content: ReportContent, present: Record<string, boolean>) {
  const CN = "一二三四五六七八九十";
  const out: Record<string, string> = {};
  let k = 0;
  for (const [key, label] of SECTIONS) {
    if (!present[key] || isHidden(content, sectionKey(key))) continue;
    out[key] = `${CN[k++]}、${label.slice(2)}`;
  }
  return out;
}
