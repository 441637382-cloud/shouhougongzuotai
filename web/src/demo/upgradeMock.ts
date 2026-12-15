// 演示模式的升级申请：客户、版本都是虚构的。通过并排期时在演示的 BI运维任务里真的建一条，进度从那条记录读回来。
import type { Channel } from "../api";
import type { Upgrade, UpgradeEvent, UpgradeForm, UpgradePrefill } from "../upgrades/api";
import { STANDARD_PLAN } from "../upgrades/api";
import { handleChanges } from "./changeMock";
import { profileOf } from "./customerMock";
import { MockHttpError } from "./httpError";
import { handlePortal } from "./portalMock";

export interface UpgradeCtx {
  me: { id: string; name: string; role: string; username: string; team: string | null };
  /** 某人在演示里的组名（BI 组、BI 运维、中台组…） */
  teamOf: (name: string) => string | null;
  groupName: (groupId: string) => string | null;
  customerOf: (groupId: string) => string | null;
  /** 这些消息（或这个群最近一轮）里客户说的话 */
  quoteOf: (groupId: string, ids: string[]) => { quote: string; ids: string[] };
}

type Row = Omit<Upgrade, "stage" | "can_edit" | "can_withdraw" | "can_approve" | "can_verify" | "events"> & { events: UpgradeEvent[] };

const ago = (min: number) => new Date(Date.now() - min * 60_000).toISOString();
/** 北京时间某天某点：days 是从今天起第几天 */
const bj = (days: number, hm: string) => {
  const d = new Date(Date.now() + days * 86_400_000).toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" });
  return new Date(`${d}T${hm}:00+08:00`).toISOString();
};

const ENV_TYPE: Record<string, string> = { 生产环境: "PROD", 测试环境: "TEST", 灾备环境: "DR" };
type Instance = { id: number; environment_type: string; business_line?: string; archived?: boolean; is_primary?: boolean };

/** 升级做完，同真实后端：演示客户资料里没有这个环境就登记一套。演示的旧系统不会按做完的记录算版本，这里替它记成已确认 */
function linkEnvironment(r: Row, ctx: UpgradeCtx): string {
  const env = r.environment;
  const me = { name: ctx.me.name, email: `${ctx.me.username}@example.com`, username: ctx.me.username, role: "support" as const };
  const portal = (path: string, query: Record<string, string>, method = "GET", body: Record<string, unknown> = {}) =>
    (handlePortal(path, new URLSearchParams(query), method, body, me) as { data: Record<string, any> }).data;
  try {
    let id = r.customer_id;
    if (!id) {
      const items: { customer_id: number; customer_name: string }[] = portal("customer-envs/customers", { customer_name: r.customer_name, page: "1", page_size: "100" }).items ?? [];
      const ids = [...new Set(items.filter((c) => c.customer_name === r.customer_name).map((c) => c.customer_id))];
      id = ids.length === 1 ? ids[0] : 0;
    }
    if (!id) return `旧系统客户资料里没找到「${r.customer_name}」，${env}没登记，版本要到客户资料手工登记`;
    const form = portal("customer-envs/workspace", { customer_id: String(id), product_type: "有数BI" });
    const instances: Instance[] = form.instances ?? [];
    const same = instances.filter((i) => !i.archived && i.environment_type === ENV_TYPE[env]);
    const mine = r.environment_instance_id ? same.filter((i) => i.id === r.environment_instance_id) : same.filter((i) => (i.business_line ?? "") === r.business_line);
    // 只在这类环境一套都没有时登记；已有的业务线对不上、或有几套分不清，都拿不准，不新增
    if (same.length && mine.length !== 1)
      return `客户资料里${mine.length ? `有 ${mine.length} 套${env}，这次没选是哪一套` : r.environment_instance_id ? `这次选的${env}已经不在了` : `已有${env}，但和这次升级的业务线对不上`}，版本要到客户资料核实`;
    const target = mine[0];
    const bi = { status: "confirmed", version: r.target_version, basis: "已完成记录", source_at: new Date().toISOString() };
    const added = { id: 0, client_key: `wb-upgrade-${r.number}`, business_line: r.business_line, environment_type: ENV_TYPE[env], name: env,
      is_primary: !instances.some((i) => i.is_primary && !i.archived), current_version_id: 0, current_version: "", memo: "", documents: [], archived: false, revision: 0, bi_version: bi };
    portal("customer-envs/workspace", {}, "PUT", { ...form, request_key: `wb-upgrade-${Date.now()}`,
      instances: target ? instances.map((i) => (i.id === target.id ? { ...i, bi_version: bi } : i)) : [...instances, added] });
    return `${target ? `客户资料里${env}` : `已在客户资料登记${env}，`}版本 ${r.target_version} 已确认`;
  } catch (e) {
    return `${env}没能登记到客户资料：${e instanceof Error ? e.message : "保存失败"}`;
  }
}

const OPS_ME = (name: string) => ({ name, role: name === "胡耀民" ? "ops_admin" : "normal_user" });
const isOps = (team: string | null) => team === "BI 运维";
const isBI = (team: string | null) => team === "BI 组" || isOps(team);

let rows: Row[] | null = null;
let seq = 3;

function base(id: string, p: Partial<Row>): Row {
  return {
    id,
    number: `SJ-${new Date().toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" }).slice(2).replace(/-/g, "")}-${id.replace(/\D/g, "").padStart(3, "0")}`,
    channel: "wecom",
    group_id: "",
    group_name: null,
    customer_name: "",
    customer_id: 0,
    environment: "生产环境",
    customer_env_id: 0,
    environment_instance_id: 0,
    environment_name: "生产环境",
    business_line: "",
    system_name: "有数BI",
    current_version: "",
    target_version: "",
    detail: "",
    customer_quote: "",
    source_message_ids: [],
    expected_time_note: "",
    expected_start: null,
    expected_end: null,
    script_upgrade: "否",
    risk_level: "low",
    risk_control: "",
    impact_scope: "",
    ...STANDARD_PLAN,
    applicant_id: null,
    applicant_name: "",
    approver_id: "u-huyaomin",
    approver_name: "胡耀民",
    status: "pending",
    reject_reason: null,
    decided_by_name: null,
    decided_at: null,
    change_id: null,
    change_code: null,
    change_status: null,
    change_progress: null,
    plan_start: null,
    plan_end: null,
    executors: [],
    synced_at: null,
    sync_error: null,
    created_at: ago(60),
    updated_at: ago(60),
    events: [],
    ...p,
  };
}

/** 通过并排期：在演示的 BI运维任务里建一条，标成已排期 */
function createChange(r: Row, approver: string) {
  const res = handleChanges(
    "ops/changes",
    new URLSearchParams(),
    "POST",
    {
      title: `${r.customer_name} 有数BI变更`,
      customer_id: r.customer_id,
      customer_name: r.customer_name,
      product_type: "有数BI",
      system_name: r.system_name,
      environment: r.environment,
      environment_name: r.environment_name,
      business_line: r.business_line,
      change_type: "release",
      risk_level: r.risk_level,
      current_version: r.current_version,
      target_version: r.target_version,
      progress: "准备中",
      script_upgrade: r.script_upgrade,
      detail: r.detail,
      issue: `客户原话：${r.customer_quote}\n来自工作台升级申请 ${r.number}（${r.group_name ?? ""}）`,
      background: `申请人 ${r.applicant_name}，审批人 ${approver}，工作台升级申请 ${r.number}`,
      plan_start_time: r.plan_start,
      plan_end_time: r.plan_end,
      time_note: r.expected_time_note,
      executors: r.executors,
      execute_steps: r.execute_steps,
      rollback_condition: r.rollback_condition,
      rollback_plan: r.rollback_plan,
      verify_method: r.verify_method,
    },
    { name: r.applicant_name, role: "normal_user" },
  ) as { data: { id: number; change_id: string; status: string; progress: string } };
  Object.assign(r, { change_id: res.data.id, change_code: res.data.change_id, change_status: res.data.status, change_progress: res.data.progress, synced_at: new Date().toISOString() });
}

function seed() {
  if (rows) return;
  rows = [
    base("up-1", {
      group_id: "g6",
      group_name: "物流客户-有数项目群",
      customer_name: "示例锦程供应链",
      customer_id: 9,
      environment: "测试环境",
      environment_name: "测试环境",
      business_line: "运营",
      current_version: "V10.0-Update10",
      target_version: "V10.0-Update12",
      detail: "升级到 V10.0-Update12，修复数据集定时刷新偶尔卡住",
      customer_quote: "物流-刘工 10:02：定时刷新又卡住了，上次说新版本修了，先给测试环境升一下吧\n物流-刘工 10:03：周四下午都可以",
      expected_time_note: "周四下午",
      applicant_id: "u-songben",
      applicant_name: "宋奔",
      created_at: ago(95),
      updated_at: ago(95),
      events: [
        { kind: "submitted", text: "提交升级申请", actor_name: "宋奔", at: ago(95) },
        { kind: "notified", text: "已通知胡耀民", actor_name: "工作台", at: ago(95) },
      ],
    }),
    base("up-2", {
      group_id: "g9",
      group_name: "医药客户-有数项目群",
      customer_name: "示例晨光医药",
      current_version: "V10.0-Update08",
      target_version: "V10.0-Update12",
      detail: "升级到 V10.0-Update12，客户要用新的移动端审批",
      customer_quote: "医药-陈主任 昨天 16:20：移动端审批那个功能我们想用，能不能直接升到最新",
      expected_time_note: "这周末",
      applicant_id: "u-jiangyu",
      applicant_name: "姜瑜",
      status: "rejected",
      reject_reason: "跨了 4 个小版本，先在测试环境升一遍验证，没问题再排生产",
      decided_by_name: "林涛",
      decided_at: ago(30),
      created_at: ago(26 * 60),
      updated_at: ago(30),
      events: [
        { kind: "submitted", text: "提交升级申请", actor_name: "姜瑜", at: ago(26 * 60) },
        { kind: "rejected", text: "退回：跨了 4 个小版本，先在测试环境升一遍验证，没问题再排生产", actor_name: "林涛", at: ago(30) },
      ],
    }),
  ];
  // 会话没接进工作台的客户：在「升级申请」页直接提的（12-15）
  rows.push(
    base("up-4", {
      channel: null,
      group_id: "",
      group_name: "",
      customer_name: "示例远帆能源",
      customer_id: 4,
      current_version: "V9.24-LTS",
      target_version: "V10.0-Update12",
      detail: "升级到 V10.0-Update12，客户要用新的大屏组件",
      customer_quote: "客户邮件：下个月要给领导演示新大屏，希望这个月内升级，周末晚上都可以",
      expected_time_note: "这个月内，周末晚上",
      applicant_id: "u-songben",
      applicant_name: "宋奔",
      created_at: ago(40),
      updated_at: ago(40),
      events: [
        { kind: "submitted", text: "直接提交升级申请（不经会话）", actor_name: "宋奔", at: ago(40) },
        { kind: "notified", text: "已通知胡耀民", actor_name: "工作台", at: ago(40) },
      ],
    }),
  );
  // 银行客户群：已经批了、排在周六晚上，BI运维任务里有对应的一条
  const bank = base("up-3", {
    group_id: "g1",
    group_name: "银行客户-有数项目群",
    customer_name: "示例银行",
    current_version: "V10.0-Update09",
    target_version: "V10.0-Update12",
    detail: "升级到 V10.0-Update12，修复报表导出 Excel 超时",
    customer_quote: "银行-王磊 08:40：报表导出 Excel 老是超时，你们说的新版本能给我们升一下吗？周六晚上弄，白天业务在用",
    expected_time_note: "周六晚上，白天业务在用",
    applicant_id: "u-jiangyu",
    applicant_name: "姜瑜",
    status: "approved",
    decided_by_name: "胡耀民",
    decided_at: ago(180),
    plan_start: bj(3, "21:00"),
    plan_end: bj(4, "00:00"),
    executors: ["胡耀民"],
    created_at: ago(300),
    updated_at: ago(180),
    events: [
      { kind: "submitted", text: "提交升级申请", actor_name: "姜瑜", at: ago(300) },
      { kind: "notified", text: "已通知胡耀民", actor_name: "工作台", at: ago(300) },
      { kind: "approved", text: "通过并排期", actor_name: "胡耀民", at: ago(180) },
    ],
  });
  createChange(bank, "胡耀民");
  bank.events.push({ kind: "old_record_created", text: `已创建 BI运维任务 ${bank.change_code}`, actor_name: "胡耀民", at: ago(180) });
  rows.push(bank);
}

/** 已排期的：从演示的 BI运维任务里读回最新进度 */
function sync(r: Row, ctx: UpgradeCtx) {
  if (r.status !== "approved" || !r.change_id) return;
  try {
    const res = handleChanges(`ops/changes/${r.change_id}`, new URLSearchParams(), "GET", {}, { name: "工作台", role: "super_admin" }) as {
      data: { status: string; progress: string; plan_start_time: string; plan_end_time: string; executors: string[] | null };
    };
    const before = stageOf(r);
    Object.assign(r, {
      change_status: res.data.status,
      change_progress: res.data.progress,
      plan_start: res.data.plan_start_time,
      plan_end: res.data.plan_end_time,
      executors: res.data.executors ?? r.executors,
      synced_at: new Date().toISOString(),
    });
    const after = stageOf(r);
    if (after !== before) r.events.push({ kind: "progress", text: `运维把进度改成 ${after}`, actor_name: "工作台", at: new Date().toISOString() });
    if (after !== before && after === "已完成") r.events.push({ kind: "env_link", text: linkEnvironment(r, ctx), actor_name: "工作台", at: new Date().toISOString() });
  } catch {
    /* 演示里读不到就保持原样 */
  }
}

function stageOf(r: Row) {
  if (r.status !== "approved") return { pending: "待审批", rejected: "已退回", withdrawn: "已撤回" }[r.status] ?? r.status;
  if (r.change_status === "canceled") return "已取消";
  return !r.change_progress || r.change_progress === "准备中" ? "已排期" : r.change_progress;
}

function out(r: Row, ctx: UpgradeCtx, detail = false): Upgrade {
  const approver = isOps(ctx.me.team);
  const mine = r.applicant_name === ctx.me.name;
  const stage = stageOf(r);
  const { events, ...rest } = r;
  return {
    ...rest,
    stage,
    can_edit: mine && ["pending", "rejected"].includes(r.status),
    can_withdraw: mine && ["pending", "rejected"].includes(r.status),
    can_approve: approver && r.status === "pending",
    can_verify: stage === "待验证" && (mine || approver),
    ...(detail ? { events: [...events] } : {}),
  };
}

function find(id: string) {
  const r = rows!.find((x) => x.id === id);
  if (!r) throw new MockHttpError(404, "升级申请不存在");
  return r;
}

function check(d: Partial<UpgradeForm>) {
  if (!["生产环境", "测试环境", "灾备环境"].includes(String(d.environment))) throw new MockHttpError(422, "请选择生产、测试或灾备环境");
  for (const [k, label] of [
    ["customer_name", "客户名称"],
    ["current_version", "当前版本"],
    ["target_version", "目标版本"],
    ["detail", "变更内容"],
  ] as const)
    if (!String(d[k] ?? "").trim()) throw new MockHttpError(422, `请填写${label}`);
}

function prefill(ctx: UpgradeCtx, d: { channel: Channel; group_id: string; message_ids?: string[] }): UpgradePrefill {
  const { quote, ids } = ctx.quoteOf(d.group_id, d.message_ids ?? []);
  const customer = ctx.customerOf(d.group_id);
  // 演示里的「AI」：客户原话里明说的版本号、时间才填
  const ver = quote.match(/(?:升级?到|升)\s*(V?\d+(?:\.\d+)+(?:-Update\d+)?)/i)?.[1] ?? "";
  const time = quote.match(/(这周[一二三四五六日天]|下周[一二三四五六日天]|周[一二三四五六日天])(晚上|下午|上午)?/)?.[0] ?? "";
  return {
    group_name: ctx.groupName(d.group_id),
    customer,
    customer_candidates: customer ? [] : ["示例山川零售", "示例银行"],
    quote,
    source_message_ids: ids,
    ops_owner: "胡耀民",
    approver: { id: "u-huyaomin", name: "胡耀民" },
    profile_versions: (profileOf(customer)?.environments ?? [])
      .filter((e) => e.product === "有数BI")
      .flatMap((e) => e.instances ?? [])
      .map((i) => ({ environment: i.env.endsWith("环境") ? i.env : `${i.env}环境`, version: i.version ?? "" }))
      .filter((i) => i.version && ["生产环境", "测试环境", "灾备环境"].includes(i.environment)),
    alerts: [],
    ai: {
      target_version: ver,
      expected_time_note: time,
      expected_start: null,
      expected_end: null,
      detail: ver ? `升级到 ${ver}${/大屏|慢/.test(quote) ? "，优化大屏打开慢" : ""}` : "",
      risk_level: "low",
      script_upgrade: /脚本/.test(quote) ? "是" : "否",
    },
    ai_error: null,
  };
}

// BI 运维组：能审批、提交时可以换成的人（#32）
const APPROVERS = [
  { id: "u-huyaomin", name: "胡耀民" },
  { id: "u-lintao", name: "林涛" },
];

export function handleUpgrades(path: string, query: URLSearchParams, method: string, data: Record<string, unknown>, ctx: UpgradeCtx): unknown {
  seed();
  const all = rows!;
  const allowed = ctx.me.role === "admin" || isBI(ctx.me.team);
  const approver = isOps(ctx.me.team);
  if (path === "upgrades/access") {
    const name = ctx.groupName(query.get("group_id") ?? "") ?? "";
    return {
      allowed,
      can_approve: approver,
      pending_count: approver ? all.filter((r) => r.status === "pending").length : 0,
      group_ok: !/BD|数据中台|知数/.test(name) || /BI|有数/.test(name),
    };
  }
  if (!allowed) throw new MockHttpError(403, "提交升级只对 BI 组开放");
  const now = new Date().toISOString();

  if (path === "upgrades/prefill" && method === "POST") return prefill(ctx, data as never);
  if (path === "upgrades/approvers") {
    const known = !!query.get("group_id") || !!query.get("customer");
    return { members: APPROVERS, auto: known ? APPROVERS[0] : null, from_owner: known ? true : null };
  }
  if (path === "upgrades/customer-info") {
    const name = (query.get("name") ?? "").trim();
    const p = profileOf(name);
    return {
      customer: p?.name ?? null,
      ops_owner: p ? "胡耀民" : null,
      profile_versions: (p?.environments ?? [])
        .filter((e) => e.product === "有数BI")
        .flatMap((e) => e.instances ?? [])
        .map((i) => ({ environment: i.env.endsWith("环境") ? i.env : `${i.env}环境`, version: i.version ?? "" }))
        .filter((i) => i.version && ["生产环境", "测试环境", "灾备环境"].includes(i.environment)),
      alerts: [],
    };
  }

  if (path === "upgrades" && method === "GET") {
    const scope = query.get("scope") ?? "mine";
    const group = query.get("group_id");
    if (scope === "approve" && !approver) throw new MockHttpError(403, "只有 BI 运维组可以审批");
    all.forEach((r) => sync(r, ctx));
    return all
      .filter((r) => (group ? r.group_id === group : true))
      .filter((r) => (scope === "mine" ? r.applicant_name === ctx.me.name : scope === "approve" ? r.status === "pending" || r.decided_by_name === ctx.me.name : true))
      .sort((a, b) => Number(b.status === "pending") - Number(a.status === "pending") || b.updated_at.localeCompare(a.updated_at))
      .map((r) => out(r, ctx));
  }
  if (path === "upgrades" && method === "POST") {
    const d = data as unknown as UpgradeForm;
    check(d);
    const who = APPROVERS.find((a) => a.id === d.approver_id) ?? APPROVERS[0];
    const id = `up-${++seq}`;
    const r = base(id, {
      ...d,
      approver_id: who.id,
      approver_name: who.name,
      channel: d.channel ?? null,
      group_id: d.channel ? d.group_id : "",
      group_name: d.channel ? ctx.groupName(d.group_id) : "",
      applicant_id: ctx.me.id,
      applicant_name: ctx.me.name,
      created_at: now,
      updated_at: now,
      events: [
        {
          kind: "submitted",
          text: (d.channel ? "提交升级申请" : "直接提交升级申请（不经会话）") + (who.id !== APPROVERS[0].id ? `，审批人选了${who.name}` : ""),
          actor_name: ctx.me.name,
          at: now,
        },
        { kind: "notified", text: `已通知${who.name}`, actor_name: "工作台", at: now },
      ],
    });
    all.unshift(r);
    return out(r, ctx, true);
  }

  const m = path.match(/^upgrades\/([\w-]+)(?:\/(withdraw|reject|approve|verify|refresh))?$/);
  if (!m) throw new MockHttpError(404, "Not Found");
  const r = find(m[1]);
  const mine = r.applicant_name === ctx.me.name;
  if (!m[2] && method === "GET") return out(r, ctx, true);
  if (!m[2] && method === "PUT") {
    if (!mine) throw new MockHttpError(403, "只有申请人可以修改");
    check(data as Partial<UpgradeForm>);
    const again = r.status === "rejected";
    const { approver_id: picked, ...rest } = data as Partial<UpgradeForm>;
    Object.assign(r, rest, { updated_at: now });
    const who = APPROVERS.find((a) => a.id === picked);
    if (who) Object.assign(r, { approver_id: who.id, approver_name: who.name });
    if (again) Object.assign(r, { status: "pending", reject_reason: null, decided_by_name: null, decided_at: null });
    r.events.push({ kind: again ? "resubmitted" : "edited", text: again ? "重新提交升级申请" : "修改升级申请", actor_name: ctx.me.name, at: now });
    return out(r, ctx, true);
  }
  if (m[2] === "withdraw") {
    if (!mine) throw new MockHttpError(403, "只有申请人可以撤回");
    Object.assign(r, { status: "withdrawn", updated_at: now });
    r.events.push({ kind: "withdrawn", text: "撤回升级申请", actor_name: ctx.me.name, at: now });
    return out(r, ctx, true);
  }
  if (m[2] === "reject") {
    if (!approver) throw new MockHttpError(403, "只有 BI 运维组可以审批");
    const reason = String(data.reason ?? "").trim();
    if (!reason) throw new MockHttpError(422, "请填写退回原因");
    Object.assign(r, { status: "rejected", reject_reason: reason, decided_by_name: ctx.me.name, decided_at: now, updated_at: now });
    r.events.push({ kind: "rejected", text: `退回：${reason}`, actor_name: ctx.me.name, at: now });
    r.events.push({ kind: "notified", text: `已通知${r.applicant_name}`, actor_name: "工作台", at: now });
    return out(r, ctx, true);
  }
  if (m[2] === "approve") {
    if (!approver) throw new MockHttpError(403, "只有 BI 运维组可以审批");
    if (r.status !== "pending") throw new MockHttpError(409, "当前状态不能审批");
    Object.assign(r, {
      plan_start: data.plan_start_time,
      plan_end: data.plan_end_time,
      executors: data.executors as string[],
      expected_time_note: [r.expected_time_note, String(data.time_note ?? "")].filter(Boolean).join("；"),
    });
    createChange(r, ctx.me.name);
    Object.assign(r, { status: "approved", decided_by_name: ctx.me.name, decided_at: now, updated_at: now });
    r.events.push({ kind: "approved", text: "通过并排期", actor_name: ctx.me.name, at: now });
    r.events.push({ kind: "old_record_created", text: `已创建 BI运维任务 ${r.change_code}`, actor_name: ctx.me.name, at: now });
    r.events.push({ kind: "notified", text: `已通知${r.applicant_name}`, actor_name: "工作台", at: now });
    return out(r, ctx, true);
  }
  if (m[2] === "refresh") {
    sync(r, ctx);
    return out(r, ctx, true);
  }
  if (m[2] === "verify") {
    sync(r, ctx);
    if (stageOf(r) !== "待验证") throw new MockHttpError(409, "当前状态不能验证");
    const cur = handleChanges(`ops/changes/${r.change_id}`, new URLSearchParams(), "GET", {}, OPS_ME("胡耀民")) as { data: { revision: number } };
    handleChanges(`ops/changes/${r.change_id}/progress`, new URLSearchParams(), "POST", { revision: cur.data.revision, progress: "已完成", note: "技术支持验证通过（工作台）" }, OPS_ME("胡耀民"));
    sync(r, ctx);
    r.events.push({ kind: "verified", text: "技术支持验证通过（工作台）", actor_name: ctx.me.name, at: now });
    return out(r, ctx, true);
  }
  throw new MockHttpError(404, "Not Found");
}
