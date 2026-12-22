// 运营看板 · 运营指标、客户问题清单的接口（后台 app/api/metrics.py，只有管理员和开发能看）
import { call, failure, post, type Channel } from "../../api";

export interface Kpi {
  value: number | null;
  prev: number | null;
}

export interface BreakdownRow {
  key: string;
  label: string;
  team: string | null;
  conversations: number;
  rounds: number;
  replied: number;
  workbench: number;
  /** AI 写好了建议、我们发的是正式答复的提问（采纳率的分母） */
  answers?: number;
  /** 采纳：原样、小改、删减着用、意思一样 */
  adopted: number;
  exact: number;
  missed?: number;
  /** AI 还没写好就发了正式答复 */
  late?: number;
  first_response_median: number | null;
  first_response_p90: number | null;
  resolve_median: number | null;
  overdue: number;
}

export interface DailyRow {
  date: string;
  conversations: number;
  rounds: number;
  replied: number;
  workbench: number;
  answers?: number;
  missed?: number;
  late?: number;
  adopted: number;
  exact: number;
  overdue: number;
  first_response_median: number | null;
  products: Record<string, number>;
}

export interface Timing {
  median: number | null;
  p90: number | null;
  natural_median: number | null;
  natural_p90: number | null;
  count: number;
}

export interface OverdueGroup {
  channel: Channel;
  group_id: string;
  group_name: string;
  customer: string | null;
  late: number;
  unreplied: number;
  last_at: string | null;
  assignee: string | null;
}

export interface CountRow {
  key: string;
  count: number;
  prev?: number;
}

export interface SendRow {
  key: string;
  name: string;
  channel: Channel;
  tasks: number;
  sent: number;
  failed: number;
  manual: number;
  success_rate: number | null;
  median_seconds: number | null;
  p90_seconds: number | null;
  queue_median_seconds: number | null;
  auto_retries: number;
  scan_alerts: number;
  recalls: number;
}

export interface CustomerRow {
  customer: string | null;
  groups: number;
  conversations: number;
  rounds: number;
  issues: number;
  tickets: number;
  first_response_median: number | null;
  overdue: number;
  positive: number;
  negative: number;
  last_at: string | null;
}

export interface Metrics {
  start: string;
  end: string;
  prev_start: string;
  prev_end: string;
  generated_at: string;
  teams: { id: string; name: string }[];
  labels: { labeled: number; pending: number; failed: number };
  kpis: Record<
    | "conversations" | "groups" | "customers" | "rounds" | "workbench_reply_rate" | "adoption_rate" | "exact_rate"
    | "first_response_median" | "resolve_median" | "overdue" | "ai_missed_rate" | "knowledge_added" | "tickets_created"
    | "send_success_rate" | "adoption_rate_raw" | "ai_missed_rate_raw" | "ai_late_rate",
    Kpi
  >;
  daily: DailyRow[];
  breakdown: { channel: BreakdownRow[]; team: BreakdownRow[]; person: BreakdownRow[] };
  response: {
    first_response: Timing & { unreplied: number };
    resolve: Timing & { open: number };
    buckets: { label: string; count: number }[];
  };
  overdue: { threshold_minutes: number; late: number; open_unreplied: number; closed_unreplied: number; groups: OverdueGroup[] };
  ai: {
    rounds: number;
    suggested: number;
    confident: number;
    workbench_replies: number;
    exact: number;
    minor: number;
    major: number;
    unused: number;
    via_chat: number;
    dismissed_auto: number;
    dismissed_manual: number;
    reopened: number;
    missed: { total: number; rewritten: number; own: number; transfer: number; escalated: number; ticket?: number };
    transfers: number;
    self_knowledge: { suggestions: number; replied: number; adopted: number; adoption_rate: number | null; others_adoption_rate: number | null };
    /** 工作台发出的回复按类：实质答复、接住、先稳住、追问 */
    reply_kinds?: Record<ReplyKindKey, number>;
    /** 群里直接说的话按类 */
    direct_kinds?: Record<ReplyKindKey, number>;
    answers?: number;
    answers_ai?: number;
    adopted?: number;
    same_meaning?: number;
    late?: number;
    followups?: number;
    unused_reasons?: Partial<Record<string, number>>;
  };
  /** 按产品线：bi 有数 / zs 知数 / ed 数据中台 / mixed 几个都有或没定 */
  products?: ProductRow[];
  /** AI 没答上最多的群，notes 是对应客户写了几条「团队补充」 */
  missed_groups?: MissedGroup[];
  knowledge: {
    candidates: number;
    approved: number;
    auto_approved: number;
    pending_review: number;
    rejected: number;
    retired: number;
    synced: number;
    eval: { at: string; set_version: number | null; total: number; passed: number; pass_rate: number | null }[];
  };
  topics: {
    products: CountRow[];
    modules: { product: string; module: string; count: number; prev: number }[];
    categories: CountRow[];
    unlabeled: number;
  };
  tickets: {
    created: number;
    closed: number;
    open: number;
    close_median: number | null;
    first_breached: number;
    resolve_breached: number;
    by_kind: CountRow[];
    by_product: CountRow[];
    ep: { filed: number; closed: number; open: number; close_median: number | null };
  };
  sending: { rows: SendRow[] };
  customers: CustomerRow[];
}

export type ReplyKindKey = "answer" | "ack" | "hold" | "ask";

export interface ProductRow {
  key: string;
  label: string;
  rounds: number;
  replied: number;
  workbench: number;
  answers: number;
  adopted: number;
  adoption_rate: number | null;
  missed: number;
  missed_rate: number | null;
  late: number;
  direct: number;
}

export interface MissedGroup {
  channel: Channel;
  group_id: string;
  group_name: string;
  customer: string | null;
  missed: number;
  rounds: number;
  notes: number | null;
}

export interface MetricsQuery {
  start: string;
  end: string;
  team: string;
  channel: "" | Channel;
}

export const fetchMetrics = (q: MetricsQuery) => call<Metrics>(`/api/ops/metrics?${new URLSearchParams({ ...q })}`);

// ---------- 客户问题清单 ----------

export interface IssueCustomer {
  customer: string;
  groups: { channel: Channel; group_id: string; group_name: string }[];
  issues: number;
  /** 旧系统记录、运维任务、工时填报合计 */
  records: number;
  tickets: number;
  last_at: string | null;
}

/** 工作台整理的问题、旧系统服务记录、工单、运维任务（旧系统里填的工时）、工时填报（以前手填的） */
export type IssueSource = "workbench" | "record" | "ticket" | "task" | "workhour";

export interface IssueItem {
  id: string;
  source: IssueSource;
  date: string;
  at: string;
  channel: Channel | null;
  group_name: string | null;
  product: string;
  module: string;
  category: string;
  summary: string;
  resolution: string;
  status: string;
  handler: string | null;
  first_response_seconds: number | null;
  ticket: string | null;
  ep: string | null;
  /** 登记的实际工时（分钟），没登记是 null */
  work_minutes: number | null;
}

export interface IssueList {
  customer: string;
  start: string;
  end: string;
  groups: { channel: Channel; group_id: string; group_name: string }[];
  profile: { level: string | null; business_status: string | null; purchased: string[]; maintenance: { label?: string; line?: string; status?: string; expire?: string | null; next_expire?: string | null }[] };
  summary: {
    total: number;
    resolved: number;
    partial: number;
    pending: number;
    by_category: CountRow[];
    by_product: CountRow[];
    first_response_median: number | null;
    tickets: number;
    workbench: number;
    records: number;
    /** 运维任务、工时填报各多少条（和前面几种是同一件事的已经并掉） */
    tasks: number;
    workhours: number;
    /** 来源里没登记解决情况的条数 */
    unknown: number;
  };
  unlabeled: number;
  items: IssueItem[];
}

export const fetchIssueCustomers = (start: string, end: string, q = "") =>
  call<{ customers: IssueCustomer[] }>(`/api/ops/metrics/customers?${new URLSearchParams({ start, end, q })}`);

export const fetchIssues = (customer: string, start: string, end: string, records: boolean) =>
  call<IssueList>(`/api/ops/metrics/issues?${new URLSearchParams({ customer, start, end, records: String(records) })}`);

export const labelIssues = (customer: string, start: string, end: string) =>
  post<{ queued: number }>("/api/ops/metrics/issues/label", { customer, start, end });

/** 导出 Excel：后台直接生成文件，这里存成下载 */
export async function exportIssues(body: { customer: string; start: string; end: string; records: boolean; tasks?: boolean; handler: boolean; exclude: string[] }) {
  const res = await fetch("/api/ops/metrics/issues/export", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw await failure(res);
  const blob = await res.blob();
  const cd = res.headers.get("content-disposition") || "";
  const star = cd.match(/filename\*=UTF-8''([^;]+)/i);
  const name = star ? decodeURIComponent(star[1]) : `${body.customer}_问题处理清单_${body.start}至${body.end}.xlsx`;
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
