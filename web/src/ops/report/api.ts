// 运营看板 · 维保报告：续保时给客户的服务报告（后台 app/api/reports.py，只有管理员和开发能看）。
// 报告生成时把数字取一次存下来（data），AI 写的文字和页面上的改动存在 content；每次生成都留一份，往年的能翻能比。
import { call, failure, post, type Channel } from "../../api";
import type { CountRow, IssueList } from "../metrics/api";

export type ReportStatus = "draft" | "final";

export interface ReportMeta {
  id: string;
  customer: string;
  start: string;
  end: string;
  title: string;
  status: ReportStatus;
  created_by: string;
  created_at: string;
  updated_by: string | null;
  updated_at: string;
}

export interface OpsTask {
  date: string;
  type: string;
  title: string;
  outcome: string;
  hours: number;
  environment: string;
  product: string;
}

export interface Upgrade {
  date: string;
  product: string;
  environment: string;
  from_version: string;
  to_version: string;
  /** ed：数据中台版本台账；bi：BI 运维任务 */
  source: "ed" | "bi";
}

export interface ProactiveItem {
  date: string;
  title: string;
  /** completed 已完成；其他按进行中写 */
  status: string;
  /** governance 运维治理；security 漏洞修复；inspection 巡检；license 授权续期 */
  kind: string;
}

export interface ReportData {
  customer: string;
  start: string;
  end: string;
  generated_at: string;
  profile: IssueList["profile"];
  groups: { channel: Channel; group_name: string }[];
  issues: {
    total: number;
    resolved: number;
    partial: number;
    pending: number;
    workbench: number;
    records: number;
    /** 工时填报补进来的问题数、没登记解决情况的问题数；12-22 以前生成的报告没有这几项 */
    workhours?: number;
    unknown?: number;
    /** 已经算在运维任务实际工时里的问题（按类别），折算工时时减掉，免得同一件事算两遍 */
    task_linked?: CountRow[];
    /** 首次响应中位数（秒，工作台接的问题），没有就是 null */
    first_response_median: number | null;
    first_response_count: number;
    /** 10 分钟内首次响应的问题数（在 first_response_count 里） */
    first_response_within_10min: number;
    /** 服务期内每个月（没有问题的月份也列出，数为 0），YYYY-MM */
    by_month: { month: string; count: number }[];
    by_category: CountRow[];
    by_product: CountRow[];
    by_module: { product: string; module: string; count: number }[];
    /** 客户明确表示认可、感谢的会话数（AI 整理会话时判的好评） */
    positive_feedback: number;
    /** 参与服务的同事人数（只给人数，不写名字） */
    handlers: number;
  };
  ops: {
    /** 旧系统运维任务的取数是否成功；失败时 ops 里都是空的，页面要提示 */
    ok: boolean;
    note: string | null;
    /** 运维实际工时合计：数据中台运维任务填报的工时 + BI 运维任务实际起止时长（单次最多算 8 小时） */
    hours: number;
    by_type: { type: string; count: number; hours: number }[];
    tasks: OpsTask[];
    upgrades: Upgrade[];
    proactive: ProactiveItem[];
  };
  /** 技术支持工时折算的默认标准（每类问题算几小时），content.standards 是页面上改过的 */
  standards: { category: string; hours: number }[];
}

export interface Highlight {
  title: string;
  date: string;
  background: string;
  action: string;
  result: string;
}

export interface ReportContent {
  title: string;
  subtitle: string;
  issuer: string;
  report_date: string;
  /** 一、服务概览的总述（AI 写，可改） */
  overview: string;
  /** 二、服务内容分析的一段话（AI 写，可改） */
  analysis: string;
  /** 四、重点服务事项（AI 从这段时间里挑 3～5 件） */
  highlights: Highlight[];
  /** 五、主动服务与隐患排查（AI 写，一条一句） */
  proactive: string[];
  /** 六、下一年度服务建议 */
  suggestions: { title: string; text: string }[];
  closing: string;
  standards: { category: string; hours: number }[];
  /** 不给客户看的指标和章节（指标 key 或 section:xxx） */
  hidden: string[];
  /** 指标卡上手改过的数字和说明 */
  kpi_text: Record<string, { value?: string; note?: string }>;
}

export interface MaintenanceReport extends ReportMeta {
  version: number;
  data: ReportData;
  content: ReportContent;
}

export interface ReportList {
  reports: ReportMeta[];
  /** 选了客户时给的默认服务期：按维保到期日往前一年（到期日在今天之后的截到今天）；不知道到期日时为近一年 */
  suggested: { start: string; end: string; basis: string } | null;
}

/** 不带客户是所有客户的报告，按生成时间从新到旧 */
export const listReports = (customer = "") =>
  call<ReportList>(`/api/ops/reports?${new URLSearchParams({ customer })}`);

export const fetchReport = (id: string) => call<MaintenanceReport>(`/api/ops/reports/${id}`);

/** 生成一份新报告（取数 + AI 写文字，十几秒到一分钟），存成草稿 */
export const createReport = (body: { customer: string; start: string; end: string; records: boolean }) =>
  post<MaintenanceReport>("/api/ops/reports", body);

/** 保存改动；version 对不上（别人先改过）后台回 409 */
export const saveReport = (id: string, body: { version: number; content: ReportContent; status?: ReportStatus }) =>
  call<MaintenanceReport>(`/api/ops/reports/${id}`, { method: "PUT", body: JSON.stringify(body) });

/** 重新取数：数字换成现在的，文字不动 */
export const refreshReport = (id: string, version: number) =>
  post<MaintenanceReport>(`/api/ops/reports/${id}/refresh`, { version });

export const deleteReport = (id: string) => call<{ ok: boolean }>(`/api/ops/reports/${id}`, { method: "DELETE" });

async function download(res: Response, fallback: string) {
  if (!res.ok) throw await failure(res);
  const blob = await res.blob();
  const cd = res.headers.get("content-disposition") || "";
  const star = cd.match(/filename\*=UTF-8''([^;]+)/i);
  const name = star ? decodeURIComponent(star[1]) : fallback;
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
  return name;
}

/** 下载 Word：页面把图表转成图片一起带过去，Word 里的图和网页上一样 */
export async function downloadWord(report: MaintenanceReport, charts: Record<string, string>) {
  const res = await fetch(`/api/ops/reports/${report.id}/docx`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ charts }),
  });
  return download(res, `${report.customer}_维保服务报告_${report.start}至${report.end}.docx`);
}
