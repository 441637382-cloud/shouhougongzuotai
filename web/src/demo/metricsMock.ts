// 演示模式里的运营指标、客户问题清单：虚构的数字（固定随机种子），不连真实数据。
import { addDays } from "../ops/data";
import type { IssueCustomer, IssueItem, IssueList, Metrics } from "../ops/metrics/api";

let seed = 20261215;
const rand = () => ((seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648);
const int = (a: number, b: number) => a + Math.floor(rand() * (b - a + 1));
const pick = <T,>(xs: T[]) => xs[Math.floor(rand() * xs.length)];

const TEAMS = [{ id: "t-bi", name: "BI 组" }, { id: "t-ed", name: "中台组" }, { id: "t-edops", name: "中台运维" }, { id: "t-biops", name: "BI 运维" }];
const PEOPLE: [string, string][] = [["姜瑜", "BI 组"], ["宋奔", "BI 组"], ["唐已杰", "BI 组"], ["史明源", "中台组"], ["王能博", "中台组"], ["陆宣任", "中台运维"], ["胡耀民", "BI 运维"]];
const CUSTOMERS = ["示例银行", "示例证券", "示例制造", "示例零售", "示例保险", "示例能源", "示例汽车", "示例医药", "示例电力", "示例物流"];
const PRODUCTS = ["有数BI", "数据中台", "知数", "指标平台"];
const CATEGORIES = ["使用咨询", "功能异常", "性能问题", "部署与集成支持", "功能增强", "体验优化"];
const MODULES: Record<string, string[]> = {
  有数BI: ["报告", "数据源", "抽取", "数据填报", "驾驶舱", "自助取数"],
  数据中台: ["离线开发", "数据同步", "任务调度", "数据质量", "权限"],
  知数: ["智能问答", "业务监测", "推送管理"],
  指标平台: ["指标管理", "指标预警"],
};

const days = (start: string, end: string) => {
  const out: string[] = [];
  for (let d = start; d <= end; d = addDays(d, 1)) out.push(d);
  return out;
};
const weekend = (d: string) => [0, 6].includes(new Date(d + "T00:00:00Z").getUTCDay());

function metrics(q: URLSearchParams): Metrics {
  seed = 20261215 + (q.get("team") || "").length * 7 + (q.get("channel") || "").length * 13;
  const start = q.get("start")!;
  const end = q.get("end")!;
  const list = days(start, end);
  const span = list.length;
  const scale = (q.get("team") ? 0.45 : 1) * (q.get("channel") === "wecom" ? 0.8 : q.get("channel") ? 0.12 : 1);
  const daily = list.map((date) => {
    const conv = Math.round((weekend(date) ? 4 : int(26, 40)) * scale);
    const rounds = Math.round(conv * (1.6 + rand() * 0.6));
    const replied = Math.round(rounds * (0.9 + rand() * 0.08));
    const workbench = Math.round(replied * (0.68 + rand() * 0.2));
    const answers = Math.round(workbench * 0.55);
    const adopted = Math.round(answers * (0.52 + rand() * 0.2));
    return {
      date, conversations: conv, rounds, replied, workbench, answers, adopted, exact: Math.round(adopted * 0.62), overdue: int(0, 3),
      first_response_median: int(120, 900),
      products: { 有数BI: Math.round(rounds * 0.45), 数据中台: Math.round(rounds * 0.35), 知数: Math.round(rounds * 0.08) },
    };
  });
  const s = (k: "conversations" | "rounds" | "replied" | "workbench" | "adopted" | "exact" | "overdue") => daily.reduce((a, r) => a + r[k], 0);
  const conv = s("conversations");
  const rounds = s("rounds");
  const wb = s("workbench");
  const exact = s("exact");
  const adopted = s("adopted");
  const minor = adopted - exact;
  const unused = Math.round(wb * 0.14);
  const major = wb - adopted - unused;
  const prev = (v: number) => Math.round(v * (0.82 + rand() * 0.3));
  const person = PEOPLE.map(([name, team]) => {
    const c = Math.round(conv / PEOPLE.length * (0.5 + rand()));
    const r = Math.round(c * 1.8);
    const w = Math.round(r * 0.72);
    return {
      key: name, label: name, team, conversations: c, rounds: r, replied: Math.round(r * 0.93), workbench: w, answers: Math.round(w * 0.55), adopted: Math.round(w * 0.55 * (0.5 + rand() * 0.25)),
      exact: Math.round(w * 0.25), first_response_median: int(90, 1500), first_response_p90: int(1800, 9000), resolve_median: int(3600, 30000), overdue: int(0, 5),
    };
  }).sort((a, b) => b.rounds - a.rounds);
  const products = [["有数BI", 0.46], ["数据中台", 0.36], ["知数", 0.1], ["指标平台", 0.05], ["其他", 0.03]].map(([k, f]) => {
    const c = Math.round(rounds * 0.62 * (f as number));
    return { key: k as string, count: c, prev: prev(c) };
  });
  const categories = CATEGORIES.map((k, i) => {
    const c = Math.round(rounds * 0.62 * [0.42, 0.27, 0.11, 0.1, 0.06, 0.04][i]);
    return { key: k, count: c, prev: prev(c) };
  });
  const modules = Object.entries(MODULES).flatMap(([p, ms]) => ms.map((m) => ({ product: p, module: m, count: int(2, 40) * (p === "知数" || p === "指标平台" ? 0.3 : 1) | 0 })))
    .map((r) => ({ ...r, count: Math.round(r.count * span / 7 * scale), prev: Math.round(r.count * span / 7 * scale * (0.7 + rand() * 0.6)) }))
    .sort((a, b) => b.count - a.count).slice(0, 12);
  return {
    start, end, prev_start: addDays(start, -span), prev_end: addDays(start, -1), generated_at: new Date().toISOString(),
    teams: TEAMS,
    labels: { labeled: 1263, pending: 8, failed: 1 },
    kpis: {
      conversations: { value: conv, prev: prev(conv) },
      groups: { value: Math.round(conv * 0.42), prev: prev(Math.round(conv * 0.42)) },
      customers: { value: Math.round(conv * 0.3), prev: prev(Math.round(conv * 0.3)) },
      rounds: { value: rounds, prev: prev(rounds) },
      workbench_reply_rate: { value: wb / s("replied"), prev: 0.71 },
      adoption_rate: { value: adopted / wb, prev: 0.58 },
      exact_rate: { value: exact / wb, prev: 0.36 },
      first_response_median: { value: 312, prev: 395 },
      resolve_median: { value: 9840, prev: 11200 },
      overdue: { value: s("overdue"), prev: prev(s("overdue")) },
      ai_missed_rate: { value: 0.16, prev: 0.19 },
      adoption_rate_raw: { value: 0.31, prev: 0.28 },
      ai_missed_rate_raw: { value: 0.27, prev: 0.32 },
      ai_late_rate: { value: 0.18, prev: 0.21 },
      knowledge_added: { value: Math.round(span * 3.4), prev: Math.round(span * 2.9) },
      tickets_created: { value: Math.round(span * 1.6), prev: Math.round(span * 1.4) },
      send_success_rate: { value: 0.981, prev: 0.964 },
    },
    daily,
    breakdown: {
      channel: [
        { key: "wecom", label: "企业微信", team: null, conversations: Math.round(conv * 0.83), rounds: Math.round(rounds * 0.84), replied: 0, workbench: 0, adopted: 0, exact: 0, first_response_median: 300, first_response_p90: 4200, resolve_median: 9000, overdue: 4 },
        { key: "dingtalk", label: "钉钉", team: null, conversations: Math.round(conv * 0.11), rounds: Math.round(rounds * 0.1), replied: 0, workbench: 0, adopted: 0, exact: 0, first_response_median: 420, first_response_p90: 6000, resolve_median: 12000, overdue: 1 },
        { key: "feishu", label: "飞书", team: null, conversations: Math.round(conv * 0.06), rounds: Math.round(rounds * 0.06), replied: 0, workbench: 0, adopted: 0, exact: 0, first_response_median: 360, first_response_p90: 5000, resolve_median: 10000, overdue: 0 },
      ],
      team: TEAMS.map((t, i) => ({ key: t.id, label: t.name, team: null, conversations: Math.round(conv * [0.5, 0.3, 0.16, 0.08][i]), rounds: Math.round(rounds * [0.52, 0.3, 0.14, 0.06][i]), replied: 0, workbench: 0, adopted: 0, exact: 0, first_response_median: 300, first_response_p90: 4000, resolve_median: 9000, overdue: 1 })),
      person,
    },
    response: {
      first_response: { median: 312, p90: 4680, natural_median: 540, natural_p90: 52000, count: conv - 6, unreplied: 6 },
      resolve: { median: 9840, p90: 61000, natural_median: 22000, natural_p90: 260000, count: conv - 21, open: 21 },
      buckets: [
        { label: "5 分钟内", count: Math.round(conv * 0.46) }, { label: "5–30 分钟", count: Math.round(conv * 0.27) },
        { label: "30 分钟–2 小时", count: Math.round(conv * 0.13) }, { label: "2 小时以上", count: Math.round(conv * 0.12) }, { label: "没回复", count: 6 },
      ],
    },
    overdue: {
      threshold_minutes: 30, late: Math.round(s("overdue") * 0.7), open_unreplied: 2, closed_unreplied: Math.round(s("overdue") * 0.3) - 2,
      groups: CUSTOMERS.slice(0, 6).map((c, i) => ({
        channel: i === 3 ? "dingtalk" : "wecom", group_id: `g${i}`, group_name: `${c}-网易${i % 2 ? "数据中台" : "有数BI"}技术支持群`, customer: c,
        late: 6 - i, unreplied: i % 3 === 0 ? 2 : 0, last_at: new Date(Date.now() - i * 86400000 - 3600000 * i).toISOString(), assignee: PEOPLE[i][0],
      })),
    },
    ai: {
      rounds, suggested: Math.round(rounds * 0.97), confident: Math.round(rounds * 0.71), workbench_replies: wb, exact, minor, major, unused, via_chat: Math.round(wb * 0.08),
      dismissed_auto: Math.round(rounds * 0.22), dismissed_manual: Math.round(rounds * 0.04), reopened: int(2, 9),
      missed: { total: Math.round(wb * 0.24), rewritten: Math.round(wb * 0.1), own: Math.round(wb * 0.09), transfer: Math.round(wb * 0.03), escalated: Math.round(wb * 0.02), ticket: 3 },
      transfers: Math.round(conv * 0.06),
      self_knowledge: { suggestions: Math.round(wb * 0.31), replied: Math.round(wb * 0.27), adopted: Math.round(wb * 0.27 * 0.74), adoption_rate: 0.74, others_adoption_rate: 0.55 },
      reply_kinds: { answer: Math.round(wb * 0.5), ack: Math.round(wb * 0.16), hold: Math.round(wb * 0.17), ask: Math.round(wb * 0.17) },
      direct_kinds: { answer: Math.round(wb * 0.7), ack: Math.round(wb * 0.4), hold: Math.round(wb * 0.3), ask: Math.round(wb * 0.2) },
      answers: Math.round(wb * 0.5), answers_ai: Math.round(wb * 0.41), adopted: Math.round(wb * 0.41 * 0.14), same_meaning: Math.round(wb * 0.02),
      late: Math.round(wb * 0.09), followups: Math.round(wb * 0.06),
      unused_reasons: { wrong: 9, long: 14, context: 7, promise: 3, style: 5, late: 4, other: 2, none: 61 },
    },
    products: [
      { key: "bi", label: "有数", rounds: Math.round(rounds * 0.3), replied: Math.round(rounds * 0.28), workbench: Math.round(wb * 0.45), answers: Math.round(wb * 0.22), adopted: Math.round(wb * 0.22 * 0.24), adoption_rate: 0.24, missed: Math.round(wb * 0.04), missed_rate: 0.17, late: Math.round(wb * 0.03), direct: Math.round(rounds * 0.05) },
      { key: "zs", label: "知数", rounds: Math.round(rounds * 0.05), replied: Math.round(rounds * 0.05), workbench: Math.round(wb * 0.07), answers: Math.round(wb * 0.04), adopted: 2, adoption_rate: 0.05, missed: 6, missed_rate: 0.3, late: 2, direct: 4 },
      { key: "ed", label: "数据中台", rounds: Math.round(rounds * 0.46), replied: Math.round(rounds * 0.4), workbench: Math.round(wb * 0.3), answers: Math.round(wb * 0.12), adopted: 2, adoption_rate: 0.02, missed: Math.round(wb * 0.05), missed_rate: 0.38, late: Math.round(wb * 0.04), direct: Math.round(rounds * 0.25) },
      { key: "mixed", label: "没定产品", rounds: Math.round(rounds * 0.19), replied: Math.round(rounds * 0.17), workbench: Math.round(wb * 0.18), answers: Math.round(wb * 0.03), adopted: 1, adoption_rate: 0.1, missed: 3, missed_rate: 0.2, late: 1, direct: Math.round(rounds * 0.06) },
    ],
    missed_groups: CUSTOMERS.slice(0, 8).map((c, i) => ({
      channel: "wecom" as const, group_id: `m${i}`, group_name: `${c}-网易${i % 3 === 1 ? "数据中台" : "有数BI"}技术支持群`, customer: i === 6 ? null : c,
      missed: 18 - i * 2, rounds: 60 - i * 5, notes: i === 6 ? null : i === 2 ? 3 : 0,
    })),
    knowledge: {
      candidates: Math.round(span * 5.2), approved: Math.round(span * 3.4), auto_approved: Math.round(span * 2.6), pending_review: 14, rejected: 6, retired: 2, synced: Math.round(span * 3.1),
      eval: [{ at: addDays(end, -13) + "T02:00:00Z", set_version: 6, total: 300, passed: 201, pass_rate: 0.67 }, { at: addDays(end, -6) + "T02:00:00Z", set_version: 7, total: 300, passed: 213, pass_rate: 0.71 }],
    },
    topics: { products, modules, categories, unlabeled: 8 },
    tickets: {
      created: Math.round(span * 1.6), closed: Math.round(span * 1.3), open: 23, close_median: 186000, first_breached: 2, resolve_breached: 4,
      by_kind: [{ key: "缺陷", count: 7 }, { key: "咨询", count: 4 }],
      by_product: [{ key: "有数BI", count: Math.round(span * 0.8) }, { key: "数据中台", count: Math.round(span * 0.6) }, { key: "知数", count: Math.round(span * 0.2) }],
      ep: { filed: Math.round(span * 0.6), closed: Math.round(span * 0.3), open: 17, close_median: 432000 },
    },
    sending: {
      rows: [
        { key: "pc1", name: "数帆小易", channel: "wecom", tasks: Math.round(wb * 0.55), sent: 0, failed: 3, manual: 1, success_rate: 0.986, median_seconds: 6.2, p90_seconds: 14, queue_median_seconds: 1.4, auto_retries: 4, scan_alerts: 1, recalls: 2 },
        { key: "pc2", name: "平台-小数", channel: "wecom", tasks: Math.round(wb * 0.3), sent: 0, failed: 2, manual: 0, success_rate: 0.979, median_seconds: 7.8, p90_seconds: 19, queue_median_seconds: 1.8, auto_retries: 2, scan_alerts: 0, recalls: 0 },
        { key: "pc3", name: "数帆小帆", channel: "wecom", tasks: Math.round(wb * 0.08), sent: 0, failed: 2, manual: 1, success_rate: 0.93, median_seconds: 9.1, p90_seconds: 26, queue_median_seconds: 2.2, auto_retries: 3, scan_alerts: 2, recalls: 0 },
        { key: "dingtalk", name: "钉钉「小易」", channel: "dingtalk", tasks: Math.round(wb * 0.05), sent: 0, failed: 0, manual: 0, success_rate: 1, median_seconds: 1.9, p90_seconds: 3.2, queue_median_seconds: 0.4, auto_retries: 0, scan_alerts: 0, recalls: 0 },
        { key: "feishu", name: "飞书机器人", channel: "feishu", tasks: Math.round(wb * 0.04), sent: 0, failed: 0, manual: 0, success_rate: 1, median_seconds: 0.8, p90_seconds: 1.5, queue_median_seconds: 0.2, auto_retries: 0, scan_alerts: 0, recalls: 0 },
      ],
    },
    customers: [...CUSTOMERS.map((c, i) => {
      const cv = Math.round(conv * (0.16 - i * 0.012));
      return { customer: c, groups: 1 + (i % 3), conversations: cv, rounds: Math.round(cv * 1.9), issues: Math.round(cv * 1.2), tickets: i % 4, first_response_median: int(120, 1200), overdue: i % 3, positive: int(1, 9), negative: i % 5 === 0 ? 1 : 0, last_at: new Date(Date.now() - i * 5 * 3600000).toISOString() };
    }), { customer: null, groups: 7, conversations: Math.round(conv * 0.05), rounds: Math.round(conv * 0.08), issues: 4, tickets: 0, first_response_median: 640, overdue: 1, positive: 0, negative: 0, last_at: new Date().toISOString() }],
  };
}

const SUMMARIES: [string, string, string, string][] = [
  ["有数BI", "报告", "使用咨询", "报告里交叉表怎么加合计行和小计"],
  ["有数BI", "数据源", "功能异常", "Hive 数据源连接测试报 Kerberos 认证失败"],
  ["有数BI", "抽取", "性能问题", "数据集定时抽取比平时慢很多，偶尔超时"],
  ["数据中台", "任务调度", "功能异常", "离线任务依赖上游表，上游延迟时下游没有等待直接失败"],
  ["有数BI", "数据填报", "使用咨询", "填报表单能不能按部门限制可填的行"],
  ["知数", "智能问答", "功能异常", "自然语言提问没有返回图表"],
  ["有数BI", "驾驶舱", "体验优化", "驾驶舱在大屏上字体太小"],
  ["数据中台", "数据同步", "部署与集成支持", "新增 Oracle 同步任务需要开哪些权限"],
];
const RESOLUTIONS = [
  "已告知在表格设置里打开「显示合计」，客户确认可以了",
  "协助更新 keytab 并重新认证，连接恢复",
  "排查为源库慢查询，已建议加索引，抽取时间恢复正常",
  "已反馈产品研发跟进，先提供手动重跑的临时办法",
  "说明可以用行权限配合填报权限实现，已发操作文档",
  "调整了数据集的问答字段后可以正常出图",
  "已记录为体验优化建议，下个版本支持自定义字号",
  "提供了所需权限清单，客户 DBA 已开通",
];

function issues(q: URLSearchParams): IssueList {
  const customer = q.get("customer") || CUSTOMERS[0];
  seed = 777 + customer.length * 31;
  const end = q.get("end")!;
  const withRecords = q.get("records") !== "false";
  const items: IssueItem[] = [];
  for (let i = 0; i < 16; i++) {
    const [product, module, category, summary] = pick(SUMMARIES);
    const date = addDays(end, -int(0, 24) - i * 2);
    const status = i === 1 ? "待跟进" : i === 4 ? "部分解决" : "已解决";
    items.push({
      id: `issue:${i}`, source: "workbench", date, at: date + "T03:12:00Z", channel: i % 6 === 5 ? "dingtalk" : "wecom",
      group_name: `${customer}-网易有数BI技术支持群`, product, module, category, summary,
      resolution: status === "待跟进" ? "已确认问题，正在等研发排查结果" : RESOLUTIONS[SUMMARIES.findIndex((s) => s[3] === summary)],
      status, handler: pick(PEOPLE)[0], first_response_seconds: int(40, 1800), ticket: i === 1 ? "GD-20261209-003" : null, ep: i === 1 ? "EP-58213" : null,
      work_minutes: i === 3 ? 90 : null,
    });
  }
  if (withRecords) {
    for (let i = 0; i < 48; i++) {  // 老客户一年的旧系统记录能有几百条，多给一些好看翻页
      const [product, module, category, summary] = pick(SUMMARIES);
      const date = addDays(end, -60 - i * 6);
      items.push({
        id: `record:${i}`, source: "record", date, at: date + "T08:00:00Z", channel: null, group_name: null, product, module: "", category,
        summary, resolution: RESOLUTIONS[SUMMARIES.findIndex((s) => s[3] === summary)], status: "已解决", handler: pick(PEOPLE)[0], first_response_seconds: null, ticket: null, ep: null,
        work_minutes: i % 5 === 0 ? 30 : null,
      });
      void module;
    }
    // 旧系统里另外登记的：运维任务带工时；早前手填的工时没登记解决情况
    const TASKS: [number, string, string, string, number][] = [
      [2, "问题排查", "neo4j 宕机排查", "调整内存参数后恢复，补了监控", 120],
      [9, "版本升级", "生产环境升级", "升级完成，抽查任务正常", 240],
      [21, "漏洞修复", "组件漏洞修复", "", 60],
    ];
    TASKS.forEach(([ago, category, summary, resolution, minutes], i) => {
      const date = addDays(end, -ago);
      items.push({
        id: `task:${i}`, source: "task", date, at: date + "T09:00:00Z", channel: null, group_name: null, product: "数据中台", module: "", category,
        summary, resolution, status: "已解决", handler: pick(PEOPLE)[0], first_response_seconds: null, ticket: null, ep: null, work_minutes: minutes,
      });
    });
    const HOURS: [number, string, string, string, number][] = [
      [118, "任务排查", "传输任务并发没有生效", "", 120],
      [131, "产品咨询", "升级评估", "", 60],
    ];
    HOURS.forEach(([ago, category, summary, resolution, minutes], i) => {
      const date = addDays(end, -ago);
      items.push({
        id: `workhour:${i}`, source: "workhour", date, at: date + "T08:30:00Z", channel: null, group_name: null, product: "数据中台", module: "", category,
        summary, resolution, status: "未登记", handler: pick(PEOPLE)[0], first_response_seconds: null, ticket: null, ep: null, work_minutes: minutes,
      });
    });
  }
  items.sort((a, b) => b.at.localeCompare(a.at));
  const count = (k: "category" | "product") => Object.entries(items.reduce<Record<string, number>>((a, i) => ({ ...a, [i[k]]: (a[i[k]] ?? 0) + 1 }), {})).map(([key, c]) => ({ key, count: c })).sort((a, b) => b.count - a.count);
  return {
    customer, start: q.get("start")!, end,
    groups: [{ channel: "wecom", group_id: "g1", group_name: `${customer}-网易有数BI技术支持群` }, { channel: "dingtalk", group_id: "g2", group_name: `${customer}数据中台对接群` }],
    profile: { level: "重要", business_status: "售后", purchased: ["有数BI", "数据中台"], maintenance: [] },
    summary: {
      total: items.length, resolved: items.filter((i) => i.status === "已解决").length, partial: items.filter((i) => i.status === "部分解决").length,
      pending: items.filter((i) => i.status === "待跟进").length, by_category: count("category"), by_product: count("product"),
      first_response_median: 312, tickets: 1, workbench: items.filter((i) => i.source === "workbench").length, records: items.filter((i) => i.source === "record").length,
      tasks: items.filter((i) => i.source === "task").length, workhours: items.filter((i) => i.source === "workhour").length,
      unknown: items.filter((i) => i.status === "未登记").length,
    },
    unlabeled: 2,
    items,
  };
}

function customers(q: URLSearchParams): { customers: IssueCustomer[] } {
  const term = (q.get("q") || "").trim();
  const names = term ? CUSTOMERS.filter((c) => c.includes(term)) : CUSTOMERS;
  return { customers: names.map((c, i) => ({ customer: c, groups: [{ channel: "wecom", group_id: `g${i}`, group_name: `${c}-网易有数BI技术支持群` }], issues: 30 - i * 2, records: 9 - (i % 4), tickets: i % 3, last_at: new Date().toISOString() })) };
}

/** 演示里导出给一个 CSV 代替 Excel（演示不生成真文件） */
function exportFile(body: { customer?: string; start?: string; end?: string }) {
  const name = `${body.customer}_问题处理清单_${body.start}至${body.end}.csv`;
  return new Response("﻿序号,日期,问题,处理结果\n1,演示,演示数据,演示数据\n", {
    status: 200,
    headers: { "Content-Type": "text/csv", "Content-Disposition": `attachment; filename*=UTF-8''${encodeURIComponent(name)}` },
  });
}

export function handleMetrics(path: string, method: string, query: URLSearchParams, data: unknown): unknown {
  if (path === "ops/metrics") return metrics(query);
  if (path === "ops/metrics/customers") return customers(query);
  if (path === "ops/metrics/issues") return issues(query);
  if (path === "ops/metrics/issues/label" && method === "POST") return { queued: 2 };
  if (path === "ops/metrics/issues/export" && method === "POST") return exportFile(data as { customer?: string; start?: string; end?: string });
  return undefined;
}
