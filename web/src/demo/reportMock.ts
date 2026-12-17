// 演示模式里的维保报告：虚构的客户和数字，存在内存里，刷新页面就没了。
import { addDays } from "../ops/data";
import type { MaintenanceReport, ReportContent, ReportData, ReportMeta } from "../ops/report/api";
import { MockHttpError } from "./httpError";

const today = () => new Intl.DateTimeFormat("sv-SE", { timeZone: "Asia/Shanghai" }).format(new Date());
const reports = new Map<string, MaintenanceReport>();
let nextId = 1;

/** 和后台 app/metrics/report.py 的 STANDARDS 一致 */
const STANDARDS: Record<string, number> = {
  使用咨询: 0.5, 产品咨询: 0.5, 业务咨询: 0.5, 其他: 0.5, 未分类: 0.5,
  任务排查: 1, 产品排查: 1, 功能异常: 1, 性能问题: 1, 运维服务: 1, 会议沟通: 1, 功能增强: 1, 体验优化: 1,
  故障处理: 2, 部署与集成支持: 2,
};

function months(start: string, end: string) {
  const out: string[] = [];
  for (let m = start.slice(0, 7); m <= end.slice(0, 7);) {
    out.push(m);
    const [y, mm] = m.split("-").map(Number);
    m = mm === 12 ? `${y + 1}-01` : `${y}-${String(mm + 1).padStart(2, "0")}`;
  }
  return out;
}

function data(customer: string, start: string, end: string): ReportData {
  const shape = [52, 96, 312, 218, 95, 182, 30, 64, 88, 120, 140, 76];
  const by_month = months(start, end).map((month, i) => ({ month, count: shape[i % shape.length] }));
  const total = by_month.reduce((s, m) => s + m.count, 0);
  const cats: [string, number][] = [["任务排查", 0.42], ["运维服务", 0.18], ["产品排查", 0.12], ["使用咨询", 0.08], ["故障处理", 0.05], ["产品咨询", 0.05], ["功能异常", 0.04], ["其他", 0.06]];
  const by_category = cats.map(([key, share]) => ({ key, count: Math.round(total * share) }));
  const tasks = [
    ["2026-12-10", "问题排查", "图数据库服务异常排查", 2, "测试环境"],
    ["2026-12-04", "运维变更", "智能问数服务配置调整", 2, "生产环境"],
    ["2026-11-23", "版本升级", "测试环境升级并替换图数据库组件", 3, "测试环境"],
    ["2026-11-09", "版本升级", "生产环境版本升级", 2, "生产环境"],
    ["2026-11-02", "问题排查", "平台首页 502 排查", 2, "生产环境"],
    ["2026-10-29", "漏洞修复", "生产环境安全漏洞修复", 1, "生产环境"],
    ["2026-10-28", "运维变更", "数据服务切换 HTTPS", 1, "生产环境"],
    ["2026-10-16", "问题排查", "数据库主备延迟处理", 1, "生产环境"],
    ["2026-09-30", "集群巡检", "季度集群巡检", 3, "生产环境"],
  ] as const;
  const byType = new Map<string, { type: string; count: number; hours: number }>();
  for (const t of tasks) {
    const r = byType.get(t[1]) ?? { type: t[1], count: 0, hours: 0 };
    r.count += 1;
    r.hours += t[3];
    byType.set(t[1], r);
  }
  return {
    customer, start, end, generated_at: new Date().toISOString(),
    profile: { level: "重要", business_status: "交付", purchased: ["数开平台"], maintenance: [{ label: "数据中台", line: "BD", status: "在保", expire: "2026-12-31" }] },
    groups: [{ channel: "wecom", group_name: `${customer}-网易-BD-支持` }, { channel: "wecom", group_name: `${customer}-网易-BD-运维` }],
    issues: {
      total, resolved: Math.round(total * 0.62), partial: Math.round(total * 0.24), pending: total - Math.round(total * 0.62) - Math.round(total * 0.24),
      workbench: 46, records: total - 46, first_response_median: 196, first_response_count: 46, first_response_within_10min: 39,
      by_month, by_category, by_product: [{ key: "数据中台", count: total }],
      by_module: [{ product: "数据中台", module: "离线开发", count: 12 }, { product: "数据中台", module: "数据传输", count: 9 }, { product: "数据中台", module: "质量监控", count: 6 }],
      positive_feedback: 14, handlers: 12,
    },
    ops: {
      ok: true, note: null,
      hours: tasks.reduce((s, t) => s + t[3], 0),
      by_type: [...byType.values()].sort((a, b) => b.hours - a.hours),
      tasks: tasks.map(([date, type, title, hours, environment]) => ({ date, type, title, hours, environment, outcome: "", product: "数据中台" })),
      upgrades: [
        { date: "2026-11-09", product: "数据中台", environment: "生产环境", from_version: "V10.0-Update06", to_version: "V10.0-Update07", source: "ed" },
        { date: "2026-11-23", product: "数据中台", environment: "测试环境", from_version: "V10.0-Update07", to_version: "V10.0-Extra07", source: "ed" },
      ],
      proactive: [
        { date: "2026-11-10", title: "告警规则缺陷排查：主备延迟告警无法触发", status: "completed", kind: "governance" },
        { date: "2026-10-29", title: "生产环境安全漏洞修复", status: "completed", kind: "security" },
        { date: "2026-09-30", title: "季度集群巡检", status: "completed", kind: "inspection" },
        { date: "2026-11-23", title: "生产环境授权到期前续期替换", status: "completed", kind: "license" },
      ],
    },
    standards: by_category.map((c) => ({ category: c.key, hours: STANDARDS[c.key] ?? 0.5 })),
  };
}

/** 指标不好看就先藏起来（和后台 report.default_hidden 一致） */
function defaultHidden(d: ReportData) {
  const out: string[] = [];
  const i = d.issues;
  if (!i.total || (i.resolved + i.partial) / i.total < 0.8) out.push("resolve");
  if (i.first_response_median === null || i.first_response_median > 1800 || i.first_response_count < 5) out.push("first_response");
  if (i.positive_feedback < 3) out.push("positive");
  return out;
}

function content(d: ReportData): ReportContent {
  const total = d.issues.total;
  return {
    title: `${d.customer}售后维保服务报告`,
    subtitle: `服务期 ${d.start} 至 ${d.end}`,
    issuer: "网易数帆 · 售后技术支持团队",
    report_date: today(),
    overview: `服务期内，网易数帆售后团队通过 ${d.groups.length} 个服务群为${d.customer}数据中台（数开平台）提供技术支持与运维保障，累计受理并处理问题 ${total} 项，覆盖任务排查、运维服务、产品排查和故障处理等场景；完成生产、测试环境版本升级 2 次及 HTTPS 改造、漏洞修复、授权续期等运维变更，保障平台平稳运行。`,
    analysis: "问题主要集中在离线任务排查和日常运维服务，合计约六成；8 月为服务高峰，与客户侧新项目上线、任务集中迁移的节奏一致。故障类问题占比约 5%，均已定位原因并给出处理方案。",
    highlights: [
      { title: "生产平台首页 502 快速定位", date: "2026-11-02", background: "凌晨生产平台首页出现 502，影响用户访问。", action: "协助核查 Nginx 与服务日志，定位为 Web 管理服务配置变更后重启所致。", result: "当天查明原因并恢复访问，同时给出变更来源核查建议，避免再次发生。" },
      { title: "生产环境版本升级至 V10.0-Update07", date: "2026-11-09", background: "原版本存在已知缺陷，客户希望获得新版本的修复与功能改进。", action: "提供升级手册和升级方案，收市后完成生产环境升级，并在测试环境先行验证新组件。", result: "升级一次完成，业务无中断，相关缺陷随版本修复。" },
      { title: "数据服务 HTTPS 改造与安全加固", date: "2026-10", background: "客户安全合规要求数据服务接口统一使用 HTTPS。", action: "评估存量调用影响，完成数据服务切换 HTTPS，并配合完成生产环境漏洞修复。", result: "满足客户安全合规要求，接口调用平稳切换。" },
    ],
    proactive: [
      "主动排查告警规则缺陷（主备延迟告警无法触发），对客户环境逐一核对并修正，避免故障漏报。",
      "授权到期前主动跟进续期，在收市后完成生产环境授权替换，不影响业务使用。",
      "开展季度集群巡检，提前发现资源与配置隐患并给出优化建议。",
    ],
    suggestions: [
      { title: "持续版本升级", text: "测试环境已验证新版本组件，建议下一服务期内择机升级生产环境，获得更多缺陷修复与性能改进。" },
      { title: "开展离线开发专题培训", text: `任务排查类问题占比最高（约 ${Math.round(0.42 * total)} 项），建议安排离线开发与数据传输专题培训，并沉淀常见问题手册，减少重复问题。` },
      { title: "续签维保，保障持续服务", text: "建议续签维保服务，持续获得版本升级、故障响应、安全漏洞修复和专属技术支持保障。" },
    ],
    closing: `感谢${d.customer}在服务期内的信任与配合。我们将持续优化服务，与您一起保障平台稳定运行、支撑业务发展。`,
    standards: d.standards,
    hidden: defaultHidden(d),
    kpi_text: {},
  };
}

const meta = (r: MaintenanceReport): ReportMeta => {
  const { data: _d, content: _c, version: _v, ...rest } = r;
  void _d; void _c; void _v;
  return rest;
};

function seed() {
  if (reports.size) return;
  const d = data("示例证券", "2025-01-01", "2025-12-31");
  const r: MaintenanceReport = {
    id: `r${nextId++}`, customer: "示例证券", start: d.start, end: d.end, title: "示例证券售后维保服务报告",
    status: "final", created_by: "易永洁", created_at: "2025-12-20T02:10:00Z", updated_by: "易永洁", updated_at: "2025-12-22T06:30:00Z",
    version: 3, data: d, content: { ...content(d), report_date: "2025-12-22" },
  };
  reports.set(r.id, r);
}

function create(body: { customer: string; start: string; end: string }) {
  const d = data(body.customer, body.start, body.end);
  const now = new Date().toISOString();
  const c = content(d);
  const r: MaintenanceReport = { id: `r${nextId++}`, customer: body.customer, start: body.start, end: body.end, title: c.title, status: "draft", created_by: "易永洁", created_at: now, updated_by: null, updated_at: now, version: 1, data: d, content: c };
  reports.set(r.id, r);
  return r;
}

export async function handleReports(path: string, method: string, query: URLSearchParams, body: unknown): Promise<unknown> {
  seed();
  if (path === "ops/reports" && method === "GET") {
    const customer = query.get("customer") || "";
    const list = [...reports.values()].filter((r) => !customer || r.customer === customer).sort((a, b) => b.created_at.localeCompare(a.created_at));
    const t = today();
    const end = "2026-12-31" < t ? "2026-12-31" : t;
    return { reports: list.map(meta), suggested: customer ? { start: addDays("2026-12-31", -364), end, basis: "维保到期 2026-12-31（任务表）往前一年" } : null };
  }
  if (path === "ops/reports" && method === "POST") {
    await new Promise((r) => setTimeout(r, 1200));
    return create(body as { customer: string; start: string; end: string });
  }
  const m = path.match(/^ops\/reports\/([^/]+)(\/refresh|\/docx)?$/);
  if (!m) return undefined;
  const r = reports.get(decodeURIComponent(m[1]));
  if (!r) throw new MockHttpError(404, "报告不存在或已删除");
  if (!m[2] && method === "GET") return r;
  if (!m[2] && method === "DELETE") {
    reports.delete(r.id);
    return { ok: true };
  }
  if (!m[2] && method === "PUT") {
    const b = body as { version: number; content: ReportContent; status?: "draft" | "final" };
    if (b.version !== r.version) throw new MockHttpError(409, "别人刚改过这份报告，请重新打开再改");
    const next = { ...r, content: b.content, title: b.content.title || r.title, status: b.status ?? r.status, version: r.version + 1, updated_by: "易永洁", updated_at: new Date().toISOString() };
    reports.set(r.id, next);
    return next;
  }
  if (m[2] === "/refresh" && method === "POST") {
    const next = { ...r, data: data(r.customer, r.start, r.end), version: r.version + 1, updated_by: "易永洁", updated_at: new Date().toISOString() };
    reports.set(r.id, next);
    return next;
  }
  if (m[2] === "/docx" && method === "POST") {
    const name = `${r.customer}_维保服务报告_${r.start}至${r.end}.txt`;
    return new Response("演示模式不生成真的 Word 文件。", { status: 200, headers: { "Content-Type": "text/plain", "Content-Disposition": `attachment; filename*=UTF-8''${encodeURIComponent(name)}` } });
  }
  return undefined;
}
