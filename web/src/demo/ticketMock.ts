// 演示模式的工单假数据：客户、内容都是虚构的
import type { StaffBrief } from "../api";
import { MockHttpError } from "./httpError";
import type {
  EpDraft,
  EpForm,
  TicketBrief,
  TicketDetail,
  TicketDraft,
  TicketEvent,
  TicketOptions,
  TicketStatus,
} from "../tickets/api";

const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();
const later = (min: number) => new Date(Date.now() + min * 60_000).toISOString();

const OPTIONS: TicketOptions = {
  kinds: [
    { value: "follow_up", label: "问题跟进" },
    { value: "rd_support", label: "研发支持" },
    { value: "suggestion", label: "产品建议" },
  ],
  priorities: [
    { value: "P0", label: "P0 紧急", desc: "生产不可用、大面积报错、数据错且影响业务", first_response: "30 分钟", resolve: "当天" },
    { value: "P1", label: "P1 高", desc: "功能不能用但有绕过办法、单个报表或任务异常", first_response: "当天", resolve: "一周（5 个工作日）" },
    { value: "P2", label: "P2 一般", desc: "咨询、体验问题、产品建议", first_response: "1 个工作日", resolve: "当月" },
  ],
  statuses: [],
  products: ["有数BI", "知数", "指标平台", "数据中台"],
  modules: {
    有数BI: ["主页", "报告", "数据源", "指标平台", "数据填报", "驾驶舱", "数据表格", "数据大屏", "数据门户", "自助取数", "智能决策", "抽取", "项目中心", "其他"],
    知数: ["首页", "智能问答", "自助问答", "数据目录", "指标管理", "权限管理", "其他"],
    指标平台: ["指标管理", "指标市场", "指标物化", "其他"],
    数据中台: [],
  },
  categories: ["功能异常", "性能问题", "数据问题", "使用咨询", "部署与集成支持", "需求建议"],
  environments: ["生产", "测试", "仿真", "验收"],
  ep_targets: {
    有数BI: { ticket: "有数BI-开发支持", suggestion: "有数BI" },
    知数: { ticket: "知数-开发支持", suggestion: "知数" },
    指标平台: { ticket: "指标平台-开发支持", suggestion: "指标平台" },
    数据中台: null,
  },
  popo_ready: true,
  rd_contacts: ["zhangsan@corp.netease.com", "lisi02@corp.netease.com"],
};

let evSeq = 0;
const ev = (min: number, actor: string, kind: TicketEvent["kind"], text: string): TicketEvent => ({
  id: `ev${++evSeq}`,
  at: ago(min),
  actor,
  kind,
  text,
  data: null,
});

const P = (id: string, name: string): StaffBrief => ({ id, name });
const LISI = P("u-lisi", "李四");
const JIANGYU = P("u-jiangyu", "姜瑜");
const TANG = P("u-tangyijie", "唐已杰");

const BODY_BANK = `场景：客户在报表中心导出「日报明细」到 Excel
环境与版本：生产环境，有数 V9.25
实际现象：点导出后一直转圈，约 5 分钟后提示「请求超时 (504)」，数据量约 120 万行
预期结果：能正常导出，或给出分批导出的办法
影响范围：【待补充：几个报表、多少用户受影响】
证据：报错截图 1 张、导出日志 1 份（已附上）
处理诉求：定位超时原因，给出导出大数据量报表的办法`;

function base(over: Partial<TicketDetail>): TicketDetail {
  return {
    id: "",
    number: "",
    title: "",
    kind: "rd_support",
    priority: "P1",
    product: "有数BI",
    module: "报告",
    customer: "",
    group_name: null,
    status: "doing",
    ep_number: null,
    assignee: LISI,
    team_name: "BI 组",
    is_collaborator: false,
    sla: { state: "ok", kind: "resolve", due_at: later(300), remaining_seconds: 18000, label: "剩 5 小时" },
    unread: false,
    attention: [],
    created_at: ago(120),
    updated_at: ago(30),
    solved_at: null,
    closed_at: null,
    category: "功能异常",
    customer_version: "",
    environment: "生产",
    body: "",
    missing: [],
    source: "conversation",
    channel: "wecom",
    group_id: null,
    conversation_id: null,
    source_suggestion_id: null,
    close_reason: null,
    merged_into: null,
    creator: LISI,
    accepted_at: ago(120),
    first_response_due: null,
    resolve_due: null,
    ep_status: null,
    ep_filed_at: null,
    ep_filed_by: null,
    ep_url: null,
    rd_contact: null,
    solution: null,
    replied_customer: false,
    candidate: null,
    collaborators: [],
    links: [],
    messages: [],
    attachments: [],
    events: [],
    permissions: { can_edit: true, can_transfer: true, can_accept: false },
    ...over,
  };
}

const BODY_PDF = `场景：客户在报告页把「月度经营分析」导出成 PDF
环境与版本：生产环境，有数 V9.24
实际现象：点导出后提示「导出失败」，后台日志报 NullPointerException（截图和日志已附上）
预期结果：能正常导出 PDF
影响范围：财务部 6 个人每月初都要导这份报告，目前全部导不出
证据：报错截图 1 张、后台日志 1 份
处理诉求：定位导出失败原因，月初前恢复导出`;

const TICKETS: TicketDetail[] = [
  base({
    id: "t7",
    number: "GD-261201-002",
    title: "【保险客户】【有数BI/报告】报告导出 PDF 失败，报 NullPointerException",
    priority: "P1",
    customer: "保险客户",
    customer_version: "V9.24",
    group_name: "保险客户-有数项目群",
    group_id: "g2",
    status: "doing",
    body: BODY_PDF,
    attachments: [
      { id: "demo-img", file_name: "导出失败截图.png", mime: "image/png", size: 182_000 },
      { id: "demo-log", file_name: "export-error.log", mime: "text/plain", size: 4_200 },
    ],
    events: [ev(90, "李四", "created", "李四从会话建单，带 2 条消息、1 张截图和 1 份日志")],
  }),
  base({
    id: "t1",
    number: "GD-261130-007",
    title: "【示例客户A】【知数/智能问答】问答提问全部报「关系模式不可信」",
    kind: "rd_support",
    priority: "P0",
    product: "知数",
    module: "智能问答",
    customer: "示例客户A",
    customer_version: "LTS9.26",
    group_name: "券商客户-知数实施群",
    group_id: "g4",
    status: "wait_rd",
    ep_number: "Ticket-45012",
    ep_status: "已受理",
    ep_url: "https://overmind-project.netease.com/v2/my_workbench/ticketdetail/Ticket-45012",
    ep_filed_by: "李四",
    ep_filed_at: ago(100),
    sla: { state: "paused", kind: "resolve", due_at: null, remaining_seconds: null, label: "暂停计时" },
    collaborators: [TANG],
    body: `场景：在智能问答里提问「上月各营业部销售额趋势」
环境与版本：生产环境，知数 LTS9.26
实际现象：所有提问都返回「关系模式不可信」报错，昨天还正常
预期结果：正常返回查询结果
影响范围：全部 40 多个业务用户都用不了智能问答
证据：截图 1 张（已附上）
处理诉求：尽快定位原因，给出恢复时间`,
    messages: [
      { id: "tm1", sender_name: "券商_陈伟", sender_kind: "wechat", content: "智能问答一直报「关系模式不可信」，昨天还好好的", sent_at: ago(130), msg_type: "text", attachment_id: null },
      { id: "tm2", sender_name: "券商_陈伟", sender_kind: "wechat", content: "今天所有人都用不了", sent_at: ago(129), msg_type: "text", attachment_id: null },
    ],
    events: [
      ev(125, "李四", "created", "李四从会话建单，带 2 条消息和 1 张截图"),
      ev(110, "李四", "collaborator_added", "李四请唐已杰协作"),
      ev(100, "李四", "ep_filed", "李四提到 EP：Ticket-45012，处理中 → 等研发"),
      ev(60, "唐已杰", "comment", "看了客户的日志，问答服务连不上元数据库，像是昨晚变更了数据库密码。已在 EP 里补充。"),
      ev(20, "系统", "status", "EP 状态变为「已受理」"),
    ],
  }),
  base({
    id: "t2",
    number: "GD-261130-004",
    title: "【银行客户】【有数BI/报告】日报明细导出 Excel 超时",
    priority: "P1",
    customer: "银行客户",
    customer_version: "V9.25",
    group_name: "银行客户-有数项目群",
    group_id: "g1",
    status: "doing",
    sla: { state: "warning", kind: "resolve", due_at: later(35), remaining_seconds: 2100, label: "剩 35 分钟" },
    attention: ["warning"],
    unread: true,
    body: BODY_BANK,
    missing: ["影响范围"],
    messages: [
      { id: "tm3", sender_name: "银行-王磊", sender_kind: "wecom", content: "日报明细导出一直转圈，最后提示 504", sent_at: ago(400), msg_type: "text", attachment_id: null },
    ],
    events: [
      ev(400, "李四", "created", "李四从会话建单，带 1 条消息、1 张截图和 1 份日志"),
      ev(240, "李四", "comment", "先让客户按月份筛选后分批导出，客户说可以先用着"),
      ev(25, "系统", "sla_warning", "给客户答复快到时限（剩 35 分钟）"),
    ],
  }),
  base({
    id: "t3",
    number: "GD-261129-012",
    title: "【零售客户】【有数BI/数据大屏】编辑后提示「报告已被删除」",
    priority: "P1",
    customer: "零售客户",
    customer_version: "V9.24",
    group_name: "零售客户-有数运维群",
    group_id: "g3",
    channel: "feishu",
    status: "to_reply",
    ep_number: "Ticket-44988",
    ep_status: "已解决",
    ep_url: "https://overmind-project.netease.com/v2/my_workbench/ticketdetail/Ticket-44988",
    sla: { state: "ok", kind: "resolve", due_at: later(200), remaining_seconds: 12000, label: "剩 3 小时" },
    attention: ["to_reply"],
    assignee: JIANGYU,
    events: [
      ev(1500, "姜瑜", "created", "姜瑜从会话建单"),
      ev(1400, "姜瑜", "ep_filed", "姜瑜提到 EP：Ticket-44988"),
      ev(40, "姜瑜", "status", "姜瑜：等研发 → 待回复客户（研发已解决，V9.24 热补丁 hf3）"),
    ],
  }),
  base({
    id: "t4",
    number: "GD-261128-003",
    title: "【制造客户】【数据中台/离线开发】离线任务偶发超时",
    kind: "rd_support",
    priority: "P2",
    product: "数据中台",
    module: "离线开发",
    customer: "制造客户",
    customer_version: "EasyData 7.3",
    group_name: "制造客户-知数交付群",
    group_id: "g2",
    channel: "dingtalk",
    status: "wait_customer",
    assignee: TANG,
    team_name: "中台组",
    sla: { state: "paused", kind: "resolve", due_at: null, remaining_seconds: null, label: "暂停计时" },
    events: [
      ev(3000, "唐已杰", "created", "唐已杰从会话建单"),
      ev(2900, "唐已杰", "status", "唐已杰：处理中 → 等客户（请客户提供最近 3 次超时的任务实例 ID）"),
    ],
  }),
  base({
    id: "t5",
    number: "GD-261130-009",
    title: "【保险客户】【知数/数据目录】希望数据目录支持按业务域批量授权",
    kind: "suggestion",
    priority: "P2",
    product: "知数",
    module: "数据目录",
    customer: "保险客户",
    customer_version: "LTS9.26",
    group_name: null,
    group_id: null,
    channel: null,
    source: "manual",
    status: "new",
    assignee: null,
    accepted_at: null,
    sla: { state: "ok", kind: "first_response", due_at: later(420), remaining_seconds: 25200, label: "剩 7 小时" },
    events: [ev(15, "李四", "created", "李四在工单页新建（电话里客户提的需求）")],
    permissions: { can_edit: true, can_transfer: true, can_accept: true },
  }),
  base({
    id: "t6",
    number: "GD-261126-002",
    title: "【银行客户】【有数BI/数据源】MySQL 数据源连接池耗尽",
    priority: "P1",
    customer: "银行客户",
    customer_version: "V9.25",
    group_name: "银行客户-有数项目群",
    group_id: "g1",
    status: "solved",
    solved_at: ago(1440),
    sla: { state: "done", kind: "resolve", due_at: null, remaining_seconds: null, label: "已解决" },
    solution: "问题：MySQL 数据源查询偶发「连接池耗尽」\n原因：数据源最大连接数默认 20，大屏 30 个组件同时刷新\n处理办法：数据源设置里把最大连接数调到 60，并把大屏刷新间隔错开\n适用产品和版本：有数 V9.2x",
    replied_customer: true,
    candidate: { id: "c9", status: "pending" },
    events: [ev(4000, "李四", "created", "李四从会话建单"), ev(1440, "李四", "solved", "李四结案：已回复客户")],
  }),
];

const brief = (t: TicketDetail): TicketBrief => {
  const {
    id, number, title, kind, priority, product, module, customer, group_name, status, ep_number, assignee, team_name,
    is_collaborator, sla, unread, attention, created_at, updated_at, solved_at, closed_at,
  } = t;
  return {
    id, number, title, kind, priority, product, module, customer, group_name, status, ep_number, assignee, team_name,
    is_collaborator, sla, unread, attention, created_at, updated_at, solved_at, closed_at,
  };
};

const OPEN: TicketStatus[] = ["new", "doing", "wait_customer", "wait_rd", "to_reply"];
const rank = (t: TicketDetail) =>
  t.sla.state === "overdue" ? 0 : t.sla.state === "warning" ? 1 : t.sla.state === "paused" ? 3 : 2;

const DRAFT: TicketDraft = {
  title: "【零售客户】【有数BI/驾驶舱】定时邮件今天没发出",
  kind: "rd_support",
  priority: "P1",
  priority_reason: "单个订阅任务异常，客户可以先手动导出",
  product: "有数BI",
  module: "驾驶舱",
  category: "功能异常",
  customer: "零售客户",
  customer_version: "V9.24",
  environment: "生产",
  customer_source: "档案卡",
  body: `场景：客户订阅了每天 8:30 发送的「门店日报」驾驶舱邮件
环境与版本：生产环境，有数 V9.24
实际现象：今天没收到邮件，昨天之前都正常
预期结果：每天按时收到订阅邮件
影响范围：【待补充：几个订阅任务、多少收件人没收到】
证据：【待补充：订阅任务名称、发送记录截图】
处理诉求：查明今天没发出的原因，补发今天的邮件`,
  missing: ["影响范围", "证据"],
  receipt: "您好，定时邮件没发出的问题已登记，我们正在查发送记录，有进展第一时间告诉您。",
  assignee: LISI,
  assignee_reason: "当前会话处理人",
  channel: "feishu",
  group_id: "g3",
  group_name: "零售客户-有数运维群",
  source_message_ids: ["m-demo"],
  attachment_ids: [],
  attachments: [],
  duplicates: [{ ...brief(TICKETS[2]), reason: "同一个群的未结工单" }],
};

let numberSeq = 10;

export function handleTickets(
  path: string,
  query: URLSearchParams,
  method: string,
  data: Record<string, unknown>,
  file: (id: string) => { id: string; filename: string; mime: string; size: number } | undefined = () => undefined,
): unknown {
  if (path === "tickets/options") return OPTIONS;
  if (path === "tickets/summary")
    return {
      attention: TICKETS.filter((t) => OPEN.includes(t.status) && t.assignee?.id === LISI.id && t.attention.length).length + 1,
      mine_open: 3,
      team_overdue: 0,
      unassigned: TICKETS.filter((t) => !t.assignee && OPEN.includes(t.status)).length,
      overdue_view: null,
    };
  if (path === "tickets/by-group") return TICKETS.filter((t) => t.group_id === query.get("group_id") && OPEN.includes(t.status)).map(brief);
  if (path === "tickets/end-check") {
    const open = TICKETS.filter((t) => t.group_id === query.get("group_id") && OPEN.includes(t.status));
    return { ask: open.length === 0, reason: open.length ? "" : "还有 1 条客户消息没回复", open_tickets: open.map(brief) };
  }
  if (path === "tickets/prefill") {
    const atts = ((data.attachment_ids as string[]) ?? []).map(file).filter((a) => !!a).map((a) => ({ id: a!.id, file_name: a!.filename, mime: a!.mime }));
    // 从会话转：聊天里的截图带一张和问题有关的，另一张 AI 判断无关、没带上
    const chat = data.group_id ? [{ id: "demo-img", file_name: "截图.png", mime: "image/png" }] : [];
    const left = data.group_id ? [{ id: "demo-img2", file_name: "手机看板截图.png", mime: "image/png" }] : [];
    const all = [...atts, ...chat];
    return {
      ...DRAFT,
      group_id: data.group_id ?? DRAFT.group_id,
      attachment_ids: all.map((a) => a.id),
      attachments: all,
      hidden_attachment_ids: left.map((a) => a.id),
      hidden_attachments: left,
    };
  }
  if (path === "tickets" && method === "POST") {
    if (data.link_to) {
      const t = TICKETS.find((x) => x.id === data.link_to)!;
      t.events.push(ev(0, "李四", "linked", "李四把「零售客户-有数运维群」的同一个问题挂到这张工单"));
      return t;
    }
    const t = base({
      ...(data as Partial<TicketDetail>),
      id: `t${100 + numberSeq}`,
      number: `GD-261130-0${++numberSeq}`,
      status: "doing",
      created_at: ago(0),
      updated_at: ago(0),
      group_name: DRAFT.group_name,
      sla: { state: "ok", kind: "resolve", due_at: later(570), remaining_seconds: 34200, label: "剩 9.5 小时" },
      events: [ev(0, "李四", "created", "李四从会话建单，带 1 条消息")],
    });
    TICKETS.unshift(t);
    return t;
  }
  if (path === "tickets") {
    const view = query.get("view");
    const state = query.get("state") ?? "open";
    const q = query.get("q") ?? "";
    // 按组筛：演示数据里工单只存了组名
    const team = query.get("team");
    const teamName = team === "none" ? null : ({ "team-bi": "BI 组", "team-zt": "中台组", "team-ops": "中台运维", "team-bi-ops": "BI 运维" } as Record<string, string>)[team ?? ""];
    const list = TICKETS.filter((t) => (state === "open" ? OPEN.includes(t.status) : !OPEN.includes(t.status)))
      .filter((t) =>
        view === "mine"
          ? t.assignee?.id === LISI.id || t.is_collaborator
          : view === "unassigned"
            ? !t.assignee
            : view === "team"
              ? !!t.assignee
              : true,
      )
      .filter((t) => !team || t.team_name === teamName)
      .filter((t) => !q || `${t.number}${t.title}${t.customer}${t.ep_number ?? ""}`.includes(q))
      .sort((a, b) => rank(a) - rank(b));
    const openOnes = TICKETS.filter((t) => OPEN.includes(t.status));
    return {
      items: list.map(brief),
      total: list.length,
      counts: {
        mine: openOnes.filter((t) => t.assignee?.id === LISI.id).length,
        team: openOnes.filter((t) => !!t.assignee).length,
        unassigned: openOnes.filter((t) => !t.assignee).length,
        all: openOnes.length,
      },
    };
  }
  const hit = path.match(/^tickets\/([^/]+)(?:\/(.+))?$/);
  if (!hit) return undefined;
  const t = TICKETS.find((x) => x.id === hit[1]);
  if (!t) throw new Error("没有这张工单");
  const action = hit[2];
  if (!action && method === "GET") {
    t.unread = false;
    return t;
  }
  if (action === "ep-matches") return {
    revision: t.updated_at,
    complete: true, reason: "",
    candidates: t.id === "t5" ? [{
      kind: "Feature", id: 100, name: t.title, state_name: "新建", confidence: "high",
      url: "https://overmind-project.netease.com/v2/my_workbench/requirementdetail/Feature-100",
      reason: "标题中客户和事项一致",
    }] : [],
  };
  if (action === "ep-link") {
    if (t.status !== "doing" || t.ep_number || t.id !== "t5" || data.kind !== "Feature" || data.id !== 100 || data.name !== t.title || data.revision !== t.updated_at)
      throw new MockHttpError(409, "请重新查重");
    t.ep_number = "Feature-100";
    t.ep_url = "https://overmind-project.netease.com/v2/my_workbench/requirementdetail/Feature-100";
    t.ep_submit_state = "linked";
    t.ep_status = "新建";
    t.status = "wait_rd";
    return t;
  }
  if (action === "ep-form") return epForm(t, Number(query.get("sub_product_id")) || undefined);
  if (action === "ep-customers") return EP_CUSTOMERS.filter((c) => c.label.includes(query.get("q") ?? "") || (query.get("q") ?? "").includes(c.label)).slice(0, 20);
  if (action === "ep-submit") {
    if (!data.ignore_duplicates && t.id === "t7")
      throw new MockHttpError(409, {
        duplicates: [
          { id: 44871, name: "【保险客户-寿险】【有数BI/报告】报告导出 PDF 偶发失败", state: 3, state_name: "已解决", url: "https://overmind-project.netease.com/v2/my_workbench/ticketdetail/Ticket-44871" },
        ],
      });
    const epId = 45100 + numberSeq++;
    const advise = t.kind === "suggestion";
    t.ep_number = `${advise ? "Feedback" : "Ticket"}-${epId}`;
    t.ep_url = `https://overmind-project.netease.com/v2/my_workbench/${advise ? "advisedetail" : "ticketdetail"}/${t.ep_number}`;
    t.ep_filed_by = "李四";
    t.ep_filed_at = ago(0);
    t.ep_status = "待受理";
    t.ep_submit_state = "created";
    t.status = "wait_rd";
    const to = String(data.handler_email);
    t.rd_contact = to;
    t.events.push(ev(0, "李四", "ep_submitted", `李四一键提到 EP：${t.ep_number}（截图 1 张已嵌进正文，回读核对一致）`));
    if (data.notify) t.events.push(ev(0, "李四", "rd_notified", `泡泡机器人已给研发 ${to} 发了工单卡片`));
    return {
      ...t,
      submit: { state: "created", ep_number: t.ep_number, url: t.ep_url, elapsed_ms: 8400, warnings: [] },
      notify: data.notify ? { ok: true, to } : undefined,
    };
  }
  if (action === "ep-reconcile") return t;
  if (action === "ep-draft")
    return {
      title: t.title,
      body: `客户：${t.customer}\n客户实际版本：${t.customer_version || "【待补充】"}\n产品：${t.product}\n业务模块：${t.module}\n问题类别：${t.category}\n\n${t.body}`,
      classification: [
        { label: "产品", value: t.product },
        { label: "业务模块", value: t.module },
        { label: "问题类别", value: t.category },
        { label: "处理模块", value: "待确认" },
      ],
      target: OPTIONS.ep_targets[t.product] ? { name: OPTIONS.ep_targets[t.product]!.ticket, kind: "工单", url: "https://overmind-project.netease.com/" } : null,
      missing: t.missing,
      ready: t.missing.length === 0,
    } satisfies EpDraft;
  if (action === "solution-draft")
    return { solution: "问题：…\n原因：…\n处理办法：…\n适用产品和版本：…" };
  if (action === "reply-draft") return { reply: "您好，之前反馈的问题研发已经修复，升级到 V9.24 热补丁 hf3 后就正常了，您这边方便的时候我们安排升级。" };
  if (action === "accept") {
    t.updated_at = new Date().toISOString();
    t.status = "doing";
    t.assignee = t.assignee ?? LISI;
    t.events.push(ev(0, "李四", "accepted", "李四接单"));
    return t;
  }
  if (action === "status") {
    const to = data.to as TicketStatus;
    t.events.push(ev(0, "李四", "status", `李四：${t.status} → ${to}${data.note ? `（${data.note}）` : ""}`));
    t.status = to;
    return t;
  }
  if (action === "comments") {
    t.events.push(ev(0, "李四", "comment", String(data.text)));
    return t;
  }
  if (action === "ep" || action === "notify-rd") {
    if (action === "ep") {
      t.ep_number = /^\d+$/.test(String(data.ep_number)) ? `Ticket-${data.ep_number}` : String(data.ep_number);
      t.ep_url = `https://overmind-project.netease.com/v2/my_workbench/ticketdetail/${t.ep_number}`;
      t.ep_filed_by = "李四";
      t.ep_filed_at = ago(0);
      t.status = "wait_rd";
      t.events.push(ev(0, "李四", "ep_filed", `李四回填了 EP 单号 ${t.ep_number}`));
    }
    const raw = String(data.rd_contact ?? "").trim().toLowerCase();
    if (!raw) return t;
    const to = raw.includes("@") ? raw : `${raw}@corp.netease.com`;
    t.rd_contact = to;
    t.events.push(ev(0, "李四", "rd_notified", `泡泡机器人已给研发 ${to} 发了工单卡片`));
    return { ...t, notify: { ok: true, to } };
  }
  const removing = action?.match(/^attachments\/(.+)$/);
  if (removing && method === "DELETE") {
    const gone = t.attachments.find((a) => a.id === removing[1]);
    if (!gone) throw new Error("这张工单里没有这个截图或文件，请刷新");
    t.attachments = t.attachments.filter((a) => a.id !== gone.id);
    t.events.push(ev(0, "李四", "attachments_removed", `李四去掉了「${gone.file_name}」`));
    return t;
  }
  if (action === "attachments") {
    const add = ((data.attachment_ids as string[]) ?? []).map(file).filter((a) => !!a && !t.attachments.some((x) => x.id === a.id));
    t.attachments.push(...add.map((a) => ({ id: a!.id, file_name: a!.filename, mime: a!.mime, size: a!.size })));
    if (add.length) t.events.push(ev(0, "李四", "attachments_added", `李四补充了 ${add.length} 个截图或文件`));
    return t;
  }
  if (action === "solve") {
    t.status = "solved";
    t.solution = String(data.solution);
    return t;
  }
  return t;
}

const EP_CUSTOMERS = ["保险客户", "保险客户-寿险", "银行客户", "某城商行", "券商客户", "零售客户", "内部-数科"].map((label, i) => ({ id: 59900 + i, label }));
const EP_MODULES: Record<string, EpForm["modules"]> = {
  有数BI: [
    { id: 2020, name: "前端", default_handler_email: "wangyanfa@corp.netease.com", default_handler_name: "王研发" },
    { id: 2021, name: "后端", default_handler_email: "zhaohouduan@corp.netease.com", default_handler_name: "赵后端" },
    { id: 2022, name: "其他", default_handler_email: null, default_handler_name: null },
  ],
  知数: [
    { id: 2216, name: "智能问答", default_handler_email: "qianwenda@corp.netease.com", default_handler_name: "钱问答" },
    { id: 2219, name: "后台管理", default_handler_email: null, default_handler_name: null },
  ],
  数据中台: [
    { id: 2301, name: "离线开发", default_handler_email: "sunlixian@corp.netease.com", default_handler_name: "孙离线" },
    { id: 2302, name: "数据集成", default_handler_email: null, default_handler_name: null },
  ],
};
// 数据中台在 EP 里是另一个子产品（933），版本是字段自带的「发现问题版本」下拉，还多一个必填的「严重程度」；
// 12-17 起按样板提：子产品可改、严重程度默认正常、模块要确认、负责人留空、报告人可改、描述三段
const EP_DATA_PLATFORM = { sub_product_id: 933, name: "EasyData/基础设施-开发支持" };
const EP_DEV_SUPPORT = [
  { id: 933, name: "EasyData/基础设施-开发支持" },
  { id: 932, name: "有数BI-开发支持" },
  { id: 1077, name: "知数-开发支持" },
  { id: 1078, name: "指标平台-开发支持" },
];

function epSections(t: TicketDetail) {
  const parts = Object.fromEntries(
    t.body.split("\n").map((l) => {
      const [k, ...rest] = l.split("：");
      return [k, rest.join("：")];
    }),
  );
  const clean = (v: string | undefined) => (v && !v.includes("待补充") ? v.trim() : "");
  return {
    version: [t.customer_version, clean(parts["环境与版本"])].filter(Boolean).join("\n"),
    summary: t.title.replace(/^(?:【[^】]*】\s*)+/, "").trim(),
    detail: Object.entries(parts)
      .filter(([k, v]) => k !== "环境与版本" && clean(v))
      .map(([k, v]) => `${k}：${v}`)
      .join("\n"),
  };
}

function epForm(t: TicketDetail, subProduct?: number): EpForm {
  const target = OPTIONS.ep_targets[t.product];
  const advise = t.kind === "suggestion";
  const platform = !advise && t.product === "数据中台";
  const supported = advise || t.kind === "rd_support" && (!!target || platform) && !!EP_MODULES[t.product];
  const esc = (v: string) => v.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  const line = (k: string, v: string) => `<p><strong>${esc(k)}：</strong>${esc(v)}</p>`;
  const images = t.attachments.filter((a) => a.mime.startsWith("image/"));
  const sections = t.body.split("\n").map((l) => {
    const [k, ...rest] = l.split("：");
    const html = line(k, rest.join("："));
    return k === "证据" ? html + images.map((a) => `<p><img src="/api/attachments/${a.id}" alt="${esc(a.file_name)}"></p>`).join("") : html;
  });
  const exact = EP_CUSTOMERS.find((c) => c.label === t.customer) ?? null;
  const sp = platform ? (EP_DEV_SUPPORT.find((o) => o.id === subProduct) ?? EP_DEV_SUPPORT[0]) : null;
  const modules = platform ? (sp!.id === 933 ? EP_MODULES.数据中台 : EP_MODULES[{ 932: "有数BI", 1077: "知数", 1078: "知数" }[sp!.id as 932]]) : (EP_MODULES[t.product] ?? []);
  const sameName = modules.find((m) => m.name === t.module);
  // 演示：工单里的模块和 EP 对不上时当作 AI 猜了第一个
  const moduleId = platform ? (sameName ?? modules[0])?.id ?? null : null;
  const epSec = platform ? epSections(t) : null;
  return {
    supported,
    reason: supported ? null : "这个产品还不能一键提",
    ...(advise ? { advise, revision: t.updated_at, projects: [{ id: 71, name: "演示项目" }] } : {}),
    target: advise ? { sub_product_id: 241, name: "有数BI", kind: "建议" } : platform
      ? { sub_product_id: sp!.id, name: sp!.name, kind: "工单", options: EP_DEV_SUPPORT }
      : target ? { sub_product_id: 932, name: target.ticket, kind: "工单" } : null,
    template: platform,
    sections: epSec,
    module_confirm: platform,
    module_guessed: platform && !sameName,
    submitter_email: "lisi@corp.netease.com",
    title: t.title,
    priority: t.priority,
    level: { P0: 1, P1: 2, P2: 3 }[t.priority],
    modules,
    module_id: moduleId,
    handler_email: platform ? null : t.rd_contact,
    customer: { query: t.customer, options: EP_CUSTOMERS.filter((c) => c.label.includes(t.customer)), selected: exact },
    version: !advise && t.product === "知数"
      ? { mode: "select", value: t.customer_version, options: [{ id: 3101, name: "LTS9.26" }, { id: 3102, name: "V9.25" }], selected_id: null }
      : platform
        ? { mode: "custom", label: "发现问题版本", value: t.customer_version, selected_id: null,
            options: [{ id: 41001, name: "EasyData V8.0" }, { id: 41002, name: "EasyData V7.3" }, { id: 41003, name: "EasyData V7.2" }] }
        : { mode: "text", value: t.customer_version, selected_id: null },
    extras: advise ? [{ id: 11, name: "是否承诺时间", selected_id: null, options: [{ id: 1, label: "否" }, { id: 2, label: "是" }] }] : platform
      ? [{ id: 1113, name: "严重程度", selected_id: 2334,
           options: [{ id: 2332, label: "严重" }, { id: 2333, label: "重要" }, { id: 2334, label: "正常" }] }]
      : [],
    description_html: [
      line("客户", t.customer), line("客户实际版本", t.customer_version), line("产品", t.product),
      line("业务模块", t.module), line("问题类别", t.category), ...sections,
    ].join(""),
    images: images.map((a) => ({ attachment_id: a.id, file_name: a.file_name })),
    files: t.attachments.filter((a) => !a.mime.startsWith("image/")).map((a) => ({ attachment_id: a.id, file_name: a.file_name })),
    missing: platform ? [] : t.missing,
    submit_state: t.ep_submit_state ?? null,
    ep_number: t.ep_number,
  };
}
