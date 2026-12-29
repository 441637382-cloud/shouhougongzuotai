// 客户资料（旧运维门户「客户环境信息」「客户标签」「客户标签关联」）的接口和口径。
// 数据、校验、权限都在旧系统；这里的标签文字、状态判断照旧系统前端的口径写，两边看到的一样。
import { portalGet, portalSend, rolesOf, type PortalUser } from "../api";

/* ---------- 类型 ---------- */

export interface InstanceDoc {
  url: string;
  name: string;
}
export interface EnvDoc extends InstanceDoc {
  scope?: "all" | "selected" | "unknown" | string;
  environment_types?: string[];
  environment_scopes?: { business_line?: string; environment_type: string }[];
}
export interface MissingItem {
  code: string;
  label?: string;
  section: string;
  instance_id?: number;
}
export type LicenseStatus = "valid" | "expiring" | "expired" | "not_started" | "invalid" | "unknown";
export interface LicenseScope {
  name: string;
  kind: string;
  starts_at?: string | null;
  expires_at?: string | null;
  period_source: "own" | "main" | "unknown" | "invalid";
  status: LicenseStatus;
  warning?: string;
}
export interface LicenseDecoded {
  license_number?: string;
  customer_name?: string;
  project_name?: string;
  environment?: string;
  fpm_number?: string;
  machine_ids?: string;
  node_size?: string;
  effective_days?: string;
  start_time?: string;
  expire_date?: string;
  apply_type?: string;
  apply_time?: string;
  owner?: string;
  notes?: string;
  modules?: { module: string; start_time?: string; effective_days?: string; auth_spec?: string }[];
}
export interface LicenseRecord {
  id: number;
  license_number: string;
  project_name: string;
  environment_raw: string;
  environment_type: string;
  customer_id: number;
  product_type: string;
  instance_id: number;
  starts_at?: string | null;
  expires_at?: string | null;
  apply_type?: string;
  node_size?: number | null;
  core_size?: number | null;
  modules: LicenseScope[];
  services: LicenseScope[];
  status: LicenseStatus;
  invalid: boolean;
  warnings: string[];
  imported_at: string;
  imported_by: string;
  decoded?: LicenseDecoded;
}
export interface LicenseState {
  record?: LicenseRecord | null;
  confirmed: boolean;
  confirmed_at?: string | null;
  confirmed_by: string;
  revision: number;
}
export interface LicenseEvent {
  id: number;
  from_license_number: string;
  to_license_number: string;
  action: string;
  operator: string;
  recorded_at: string;
  note: string;
}
export interface BIVersion {
  status?: string;
  version?: string;
  reason?: string;
  reason_code?: string;
  basis?: string;
  source_at?: string;
  planned_version?: string;
  planned_at?: string;
}
export interface ServiceProduct {
  product_type: string;
  /** in_progress 维保中 / published 待认领 / completed 已结束 / unknown 待核实；没有就是没关联服务任务 */
  state: string;
  tech_support: string;
  ops_support: string;
  /** task：来自售后任务（只读）；manual：手填；missing：没有 */
  tech_support_source?: string;
  ops_support_source?: string;
  service_count: number;
  source_task_count: number;
  task_ids: number[];
}
/** 列表里每个环境的摘要 */
export interface InstanceSummary {
  id: number;
  business_line?: string;
  environment_type: string;
  name: string;
  primary?: boolean;
  version?: string;
  version_status?: string;
  bi_version?: BIVersion;
  license?: LicenseState;
  archived: boolean;
  documents?: InstanceDoc[];
  missing_items: MissingItem[];
}
export interface ProductSummary {
  id: number;
  customer_id: number;
  product_type: string;
  env_address: string;
  documents?: EnvDoc[] | null;
  tech_support: string;
  ops_support: string;
  deploy_owner: string;
  remark: string;
  updated_at: string;
  workspace?: { instances: InstanceSummary[]; missing_items: MissingItem[]; registered: boolean };
  service_product?: ServiceProduct;
}
export interface CustomerRow {
  customer_id: number;
  customer_name: string;
  product_types: string;
  detail_count: number;
  details: ProductSummary[] | null;
  service_products?: ServiceProduct[] | null;
  updated_at: string;
}
/** 环境资料（一家客户的一个产品），编辑时整份提交 */
export interface Instance {
  id: number;
  client_key: string;
  business_line?: string;
  environment_type: string;
  name: string;
  is_primary: boolean;
  current_version_id: number;
  current_version: string;
  memo: string;
  documents?: InstanceDoc[] | null;
  archived: boolean;
  revision?: number;
  version_source?: string;
  version_source_task_id?: number;
  version_source_title?: string;
  version_source_at?: string;
  version_confirmed?: boolean;
  version_registered?: boolean;
  bi_version?: BIVersion;
  license?: LicenseState;
  created_at?: string;
  updated_at?: string;
  updated_by?: string;
}
export interface Workspace {
  business_line_options?: string[];
  customer_id: number;
  customer_env_id: number;
  customer_name: string;
  product_type: string;
  revision: string;
  registered: boolean;
  can_manage_versions: boolean;
  can_manage_licenses?: boolean;
  can_delete?: boolean;
  env_address: string;
  documents?: EnvDoc[] | null;
  tech_support: string;
  ops_support: string;
  deploy_owner: string;
  remark: string;
  service_product?: ServiceProduct;
  instances: Instance[];
  created_at?: string;
  updated_at?: string;
}
export interface RemarkChange {
  id: number;
  before: string;
  after: string;
  operator_name: string;
  recorded_at: string;
}
export interface EDVersion {
  id: number;
  version: string;
  notes: string;
  enabled: boolean;
  customer_ids?: number[];
  created_at: string;
}
export interface VersionEvent {
  id: number;
  kind: string;
  result: string;
  from_version: string;
  to_version: string;
  effective_at: string | null;
  recorded_at: string;
  operator: string;
  task_id: number;
  note: string;
}
/** 客户（旧系统里叫客户标签） */
export interface CustomerTag {
  id: number;
  name: string;
  group: string;
  description: string;
  created_at: string;
}
export interface ProjectRelation {
  id: number;
  project_no_oa: string;
  simple_name: string;
  project_name: string;
  company_name: string;
  create_time: string;
  is_agent: string;
  sign_type: string;
  product_lines: string;
  closing_standard: string;
  closing_time: string;
  maintenance_months: number;
  remark: string;
}

/* ---------- 接口 ---------- */

export interface ListFilters {
  customer_name?: string;
  product_type?: string;
  quick_view?: string;
  service_status?: string;
  license_status?: string;
  environment_type?: string;
}
export const listCustomers = (f: ListFilters, page: number, pageSize: number) =>
  portalGet<{ items: CustomerRow[] | null; total: number }>("customer-envs/customers", { ...f, page, page_size: pageSize });

export const fetchWorkspace = (customerId: number, product: string, environmentId?: number) =>
  portalGet<Workspace>("customer-envs/workspace", {
    customer_id: customerId, product_type: product, customer_env_id: environmentId,
  });
export const saveWorkspace = (body: unknown) => portalSend<Workspace>("PUT", "customer-envs/workspace", body);
export const deleteProduct = (customerEnvId: number) => portalSend<unknown>("DELETE", `customer-envs/${customerEnvId}`);

export const fetchRemarkHistory = (customerId: number, product: string, page: number) =>
  portalGet<{ items: RemarkChange[] | null; total: number }>("customer-envs/remark-history", {
    customer_id: customerId,
    product_type: product,
    page,
    page_size: 10,
  });

let versionsCache: Promise<EDVersion[]> | null = null;
/** 数开平台登记过的版本，新的在前；客户专属的定制版本只给那家客户看 */
export function fetchEDVersions(customerId: number) {
  versionsCache ??= portalGet<{ items: EDVersion[] | null }>("ops/ed-versions").then((d) => sortVersions(d?.items ?? []));
  versionsCache.catch(() => (versionsCache = null));
  return versionsCache.then((xs) => xs.filter((v) => !v.customer_ids?.length || v.customer_ids.includes(customerId)));
}
const collator = new Intl.Collator("en", { numeric: true, sensitivity: "base" });
function sortVersions(items: EDVersion[]) {
  const series = (v: string) =>
    v
      .match(/(?:^|[-\s])V?(\d+)(?:\.(\d+))?/i)
      ?.slice(1)
      .map((x) => Number(x || 0)) ?? [0, 0];
  return [...items].sort((a, b) => {
    const av = series(a.version);
    const bv = series(b.version);
    return bv[0] - av[0] || bv[1] - av[1] || (Date.parse(b.created_at) || 0) - (Date.parse(a.created_at) || 0) || collator.compare(b.version, a.version);
  });
}
export const fetchVersionHistory = (instanceId: number) =>
  portalGet<{ items: VersionEvent[] | null; total: number }>("ops/ed-versions/history", { instance_id: instanceId, page: 1, page_size: 20 });

export const fetchLicenseCandidates = (customerId: number, product: string, instanceId: number, environmentType: string, q: string) =>
  portalGet<{ items: LicenseRecord[] | null; total: number }>("customer-env-licenses", {
    customer_id: customerId,
    product_type: product,
    instance_id: instanceId,
    // 已保存的环境以库里的类型为准，旧系统按 instance_id 取；没保存的才按类型筛
    environment_type: instanceId ? undefined : environmentType,
    q,
    page: 1,
    page_size: 20,
  });
export const fetchLicenseHistory = (customerId: number, product: string, instanceId: number) =>
  portalGet<{ items: LicenseEvent[] | null }>("customer-env-licenses/history", { customer_id: customerId, product_type: product, instance_id: instanceId });
export const parseLicense = (content: string) => portalSend<LicenseDecoded>("POST", "customer-env-licenses/parse", { content });
export const importLicense = (body: {
  customer_id: number;
  product_type: string;
  instance_id: number;
  environment_type: string;
  content: string;
  file_name?: string;
}) => portalSend<unknown>("POST", "customer-env-licenses/import/manual", body);

let tagsCache: Promise<CustomerTag[]> | null = null;
export function fetchTags(fresh = false) {
  if (!tagsCache || fresh) {
    tagsCache = portalGet<CustomerTag[] | null>("customers/tags").then((d) => d ?? []);
    tagsCache.catch(() => (tagsCache = null));
  }
  return tagsCache;
}
export const saveTag = (id: number | null, body: { name: string; group: string; description: string }) =>
  id ? portalSend<CustomerTag>("PUT", `customers/tags/${id}`, body) : portalSend<CustomerTag>("POST", "customers/tags", body);
export const deleteTag = (id: number) => portalSend<unknown>("DELETE", `customers/tags/${id}`);

export const fetchProjects = (customerName: string) =>
  portalGet<{ items: ProjectRelation[] | null; total: number }>("customers/project-tags-related", { customer_name: customerName });
export const saveProject = (id: number | null, body: Omit<ProjectRelation, "id" | "create_time">) =>
  id ? portalSend<unknown>("PUT", `customers/project-tags-related/${id}`, body) : portalSend<unknown>("POST", "customers/project-tags-related", body);

/** 结项标准、产品线的字典（没权限读字典时为空，表单退回手填） */
export const fetchCodes = () =>
  portalGet<{ code_type: string; code_name: string }[] | null>("customers/maintenance-dynamics/codes")
    .then((codes) => ({
      productLines: [...new Set((codes ?? []).filter((c) => c.code_type === "1003").map((c) => c.code_name.trim()).filter(Boolean))],
      closingStandards: [...new Set((codes ?? []).filter((c) => c.code_type === "1004").map((c) => c.code_name.trim()).filter(Boolean))],
    }))
    .catch(() => ({ productLines: [] as string[], closingStandards: [] as string[] }));

/* ---------- 权限 ---------- */

/** 新建、修改、删除客户，维护项目关联：超级管理员、管理员、客户中心管理员 */
export const isCustomerAdmin = (u: Pick<PortalUser, "role"> | null) =>
  rolesOf(u).some((r) => r === "super_admin" || r === "admin" || r === "customer_center_admin");

/* ---------- 口径 ---------- */

/** 能登记环境资料的产品 */
export const PRODUCTS = ["数开平台", "有数BI"];
/** 旧数据里产品写法不一，环境资料只分数开平台、有数BI 两类（照旧系统归并） */
export function normProduct(raw?: string | null) {
  const s = String(raw ?? "").trim();
  const up = s.toUpperCase();
  if (s === "数开平台" || ["ED+NDH", "NDH+ED", "NDH"].includes(up) || ["指标平台", "实时计算", "标签画像", "数据服务"].includes(s)) return "数开平台";
  if (s === "有数BI" || s === "知数" || up === "BI" || up === "CHATBI") return "有数BI";
  return s;
}
/** 一家客户的产品：有环境资料的、有服务任务的，数开平台在前 */
export function rowProducts(row: Pick<CustomerRow, "details" | "service_products">) {
  const order = (p: string) => (p === "数开平台" ? 0 : p === "有数BI" ? 1 : 2);
  return [...new Set([...(row.details ?? []).map((d) => normProduct(d.product_type)), ...(row.service_products ?? []).map((s) => normProduct(s.product_type))])]
    .filter(Boolean)
    .sort((a, b) => order(a) - order(b) || a.localeCompare(b, "zh-CN"));
}
export const productShort = (p: string) => (p === "数开平台" ? "ED" : p === "有数BI" ? "BI" : p);

export const ENV_TYPES: [string, string][] = [
  ["PROD", "生产环境"],
  ["TEST", "测试环境"],
  ["DR", "灾备环境"],
  ["SIM", "仿真环境"],
  ["DEV", "开发环境"],
  ["PRE", "预发环境"],
  ["UAT", "验收环境"],
  ["STRESS", "压测环境"],
  ["TRIAL", "试用环境"],
  ["POC", "POC环境"],
  ["DEMO", "演示环境"],
  ["INTERNAL", "内部环境"],
  ["OTHER", "其他环境"],
];
export const envLabel = (t: string) => ENV_TYPES.find(([k]) => k === t)?.[1] ?? (t || "类型未登记");

// 历史脚本在环境名后面加过「（任务补录）」，显示时去掉；名称和类型一样时不重复显示
const LEGACY_SUFFIX = /\s*[（(]\s*任务补录\s*[）)]\s*$/;
export const cleanName = (n?: string) => (n ?? "").replace(LEGACY_SUFFIX, "").trim();
export const customName = (i: { environment_type: string; name?: string }) => {
  const n = cleanName(i.name);
  return n && n !== envLabel(i.environment_type) ? n : "";
};
/** 「生产环境 · 国内业务 · 主集群」 */
export const instanceLabel = (i: { environment_type: string; name?: string; business_line?: string }) =>
  [envLabel(i.environment_type), (i.business_line ?? "").trim(), customName(i)].filter(Boolean).join(" · ");

export const SERVICE_LABEL: Record<string, string> = {
  in_progress: "维保中",
  published: "待认领",
  completed: "已结束",
  unknown: "待核实",
  unlinked: "未关联服务任务",
};
export const SERVICE_FILTERS: [string, string][] = [
  ["in_progress", "维保中"],
  ["published", "待认领"],
  ["completed", "已结束"],
  ["unknown", "待核实"],
  ["unlinked", "未关联服务任务"],
];
export const LICENSE_FILTERS: [string, string][] = [
  ["registered", "已登记"],
  ["unregistered", "未登记"],
  ["valid", "授权期内"],
  ["expiring", "30 天内到期"],
  ["expired", "已到期"],
  ["not_started", "未生效"],
  ["invalid", "数据异常"],
  ["unknown", "期限待核实"],
];
export const QUICK_VIEWS: [string, string][] = [
  ["", "全部"],
  ["mine", "我负责的"],
  ["missing", "资料待补"],
  ["pending", "版本待核实"],
  ["unregistered", "未建档"],
];

const DAY = 86400_000;
/** 主授权的状态：模块在主授权期内按永久算，只看主授权的起止 */
export function licenseStatus(r: Pick<LicenseRecord, "starts_at" | "expires_at" | "invalid">, now = Date.now()): LicenseStatus {
  if (r.invalid) return "invalid";
  if (!r.starts_at || !r.expires_at) return "unknown";
  const start = Date.parse(r.starts_at);
  const end = Date.parse(r.expires_at);
  if (!Number.isFinite(start) || !Number.isFinite(end) || end < start) return "invalid";
  if (now < start) return "not_started";
  if (now > end) return "expired";
  return end - now <= 30 * DAY ? "expiring" : "valid";
}
/** 有效期超过十年的按长期授权显示 */
export const licenseLongTerm = (r: LicenseRecord) =>
  licenseStatus(r) === "valid" && !!r.starts_at && !!r.expires_at && Date.parse(r.expires_at) - Date.parse(r.starts_at) > 3650 * DAY;
export const LICENSE_LABEL: Record<LicenseStatus, string> = {
  valid: "授权期内",
  expiring: "即将到期",
  expired: "已到期",
  not_started: "未生效",
  invalid: "数据异常",
  unknown: "期限待核实",
};
/** License 日期按北京时间的日子算 */
export function licenseDate(v?: string | null) {
  if (!v || v.startsWith("0001-01-01")) return "未提供";
  const d = new Date(v);
  return Number.isNaN(d.getTime()) ? "待核对" : d.toLocaleDateString("sv-SE", { timeZone: "Asia/Shanghai" });
}
export function scopePeriod(s: LicenseScope, r: LicenseRecord) {
  const main = s.period_source === "main";
  if (s.kind === "module" && main) {
    const st = licenseStatus(r);
    if (st === "valid" || st === "expiring") return "主授权期内长期有效";
    if (st === "expired") return "主授权已到期";
    if (st === "not_started") return "主授权还没生效";
    return "主授权期限待核实";
  }
  if (!main && !s.starts_at && !s.expires_at) return s.period_source === "invalid" ? "期限数据异常" : "文件里没写期限";
  return `${licenseDate(s.starts_at || (main ? r.starts_at : null))} 至 ${licenseDate(s.expires_at || (main ? r.expires_at : null))}`;
}

/** 只认 http、https 的链接，别的当成地址要核实 */
export function safeURL(raw?: string) {
  try {
    const u = new URL((raw ?? "").trim());
    return u.protocol === "http:" || u.protocol === "https:" ? u.href : "";
  } catch {
    return "";
  }
}
export function cleanDocs(docs?: { url?: string; name?: string }[] | null): InstanceDoc[] {
  const seen = new Set<string>();
  const out: InstanceDoc[] = [];
  for (const d of docs ?? []) {
    const url = (d?.url ?? "").trim();
    if (!url || seen.has(url)) continue;
    seen.add(url);
    out.push({ url, name: (d?.name ?? "").trim() });
  }
  return out;
}
/** 产品级的旧文档（还没分到具体环境的） */
export function productDocs(envAddress?: string, docs?: EnvDoc[] | null): EnvDoc[] {
  const meta = new Map((docs ?? []).map((d) => [d.url.trim(), d]));
  return [
    ...new Set(
      (envAddress ?? "")
        .split(/\r\n?|\n/)
        .map((l) => l.trim())
        .filter(Boolean),
    ),
  ].map((url) => ({ url, name: meta.get(url)?.name ?? "", scope: meta.get(url)?.scope ?? "unknown", environment_types: meta.get(url)?.environment_types ?? [] }));
}

/** 老数据只有产品级文档、具体环境下没有时，按登记的适用范围分到各环境（和旧系统一样的分法） */
export function spreadLegacyDocs<T extends { id: number; environment_type: string; business_line?: string; archived?: boolean; documents?: InstanceDoc[] | null }>(
  instances: T[],
  envAddress?: string,
  docs?: EnvDoc[] | null,
): (T & { documents: InstanceDoc[] })[] {
  const normalized = instances.map((i) => ({ ...i, documents: cleanDocs(i.documents) }));
  if (normalized.some((i) => i.documents.length)) return normalized;
  const legacy = productDocs(envAddress, docs);
  const open = normalized.map((i, n) => (i.archived ? -1 : n)).filter((n) => n >= 0);
  if (!legacy.length || !open.length) return normalized;
  const saved = open.filter((n) => normalized[n].id > 0);
  const broad = saved.length ? saved : open;
  const buckets = normalized.map(() => [] as InstanceDoc[]);
  for (const d of legacy) {
    let targets: number[] = [];
    if (d.scope === "selected") {
      targets = open.filter((n) => {
        const i = normalized[n];
        const scopes = d.environment_scopes ?? [];
        return scopes.length
          ? scopes.some((s) => s.environment_type === i.environment_type && (s.business_line ?? "").trim() === (i.business_line ?? "").trim())
          : (d.environment_types ?? []).includes(i.environment_type);
      });
      if (!targets.length) targets = [broad[0]];
    } else if (d.scope === "all") targets = broad;
    else targets = [broad[0]];
    for (const n of targets) buckets[n].push({ url: d.url, name: d.name });
  }
  return normalized.map((i, n) => ({ ...i, documents: cleanDocs(buckets[n]) }));
}

/** 保存时把各环境的文档汇总成产品级的（旧系统列表、导出还在用产品级字段） */
export function rollupDocs(instances: { environment_type: string; business_line?: string; archived?: boolean; remove?: boolean; documents?: InstanceDoc[] | null }[], fallback: InstanceDoc[]) {
  const open = instances.filter((i) => !i.archived && !i.remove);
  if (!open.length) {
    const f = cleanDocs(fallback);
    return { env_address: f.map((d) => d.url).join("\n"), documents: f.map((d) => ({ ...d, scope: "unknown", environment_types: [] as string[] })) };
  }
  const byURL = new Map<string, { url: string; name: string; types: string[]; scopes: { business_line: string; environment_type: string }[] }>();
  for (const i of open) {
    const line = (i.business_line ?? "").trim();
    for (const d of cleanDocs(i.documents)) {
      let e = byURL.get(d.url);
      if (!e) byURL.set(d.url, (e = { url: d.url, name: d.name, types: [], scopes: [] }));
      else if (!e.name && d.name) e.name = d.name;
      if (i.environment_type && !e.types.includes(i.environment_type)) e.types.push(i.environment_type);
      if (i.environment_type && !e.scopes.some((s) => s.business_line === line && s.environment_type === i.environment_type))
        e.scopes.push({ business_line: line, environment_type: i.environment_type });
    }
  }
  const documents = [...byURL.values()].map((e) => ({
    url: e.url,
    name: e.name,
    scope: e.types.length ? "selected" : "unknown",
    environment_types: e.types,
    ...(e.scopes.length ? { environment_scopes: e.scopes } : {}),
  }));
  return { env_address: documents.map((d) => d.url).join("\n"), documents };
}

/** 负责人字段里的名字（逗号、顿号分隔，去掉「未设置」之类的占位） */
export const names = (raw?: string | null) => [
  ...new Set(
    (raw ?? "")
      .split(/[，,、]/)
      .map((n) => n.trim())
      .filter((n) => n && !["-", "—", "未设置", "未分配"].includes(n)),
  ),
];

/** 一个产品的负责人：来自售后任务的优先，没有就用手填的 */
export function owners(p: { tech_support?: string; ops_support?: string; deploy_owner?: string } | undefined, s: ServiceProduct | undefined) {
  return {
    tech: names(s?.tech_support || p?.tech_support),
    ops: names(s?.ops_support || p?.ops_support),
    deploy: names(p?.deploy_owner),
  };
}

/** 旧系统的时间零值 */
export const zeroTime = (v?: string | null) => !v || v.startsWith("0001-01-01");

export function newKey() {
  return typeof crypto !== "undefined" && crypto.randomUUID
    ? crypto.randomUUID()
    : "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (t) => {
        const v = Math.floor(Math.random() * 16);
        return (t === "x" ? v : (v & 3) | 8).toString(16);
      });
}

/** 两段备注逐行比对（和旧系统一样：保留原文，只标出增删的行） */
export function remarkDiff(before: string, after: string): { kind: "same" | "removed" | "added"; text: string }[] {
  const left = before === "" ? [] : before.split("\n");
  const right = after === "" ? [] : after.split("\n");
  let start = 0;
  while (start < left.length && start < right.length && left[start] === right[start]) start++;
  let end = 0;
  while (end < left.length - start && end < right.length - start && left[left.length - 1 - end] === right[right.length - 1 - end]) end++;
  const a = left.slice(start, left.length - end);
  const b = right.slice(start, right.length - end);
  const out: { kind: "same" | "removed" | "added"; text: string }[] = left.slice(0, start).map((text) => ({ kind: "same", text }));
  if ((a.length + 1) * (b.length + 1) > 250_000) {
    a.forEach((text) => out.push({ kind: "removed", text }));
    b.forEach((text) => out.push({ kind: "added", text }));
  } else {
    const w = b.length + 1;
    const common = new Uint16Array((a.length + 1) * w);
    for (let i = a.length - 1; i >= 0; i--)
      for (let j = b.length - 1; j >= 0; j--)
        common[i * w + j] = a[i] === b[j] ? common[(i + 1) * w + j + 1] + 1 : Math.max(common[(i + 1) * w + j], common[i * w + j + 1]);
    let i = 0;
    let j = 0;
    while (i < a.length || j < b.length) {
      if (i < a.length && j < b.length && a[i] === b[j]) {
        out.push({ kind: "same", text: a[i++] });
        j++;
      } else if (i < a.length && (j === b.length || common[(i + 1) * w + j] >= common[i * w + j + 1])) out.push({ kind: "removed", text: a[i++] });
      else out.push({ kind: "added", text: b[j++] });
    }
  }
  left.slice(left.length - end).forEach((text) => out.push({ kind: "same", text }));
  return out;
}

/** 版本记录的动作、结果 */
export const VERSION_KIND: Record<string, string> = { baseline: "历史登记", initial: "初始登记", upgrade: "升级", rollback: "回滚", correction: "更正" };
export const VERSION_RESULT: Record<string, string> = { success: "成功", failed: "失败", cancelled: "取消", unverified: "待核实" };

/** 版本来源说明（照旧系统） */
export function versionSource(i: Instance) {
  if (i.version_source === "permission_required") return i.version_source_title || "历史升级版本待运维确认";
  if (!i.current_version) return "版本未登记";
  if (i.version_source === "completed_task") return "来自已完成的版本升级任务";
  if (i.version_source === "reviewed_event") return "来自历史升级记录";
  if (i.version_source === "ledger") return "来自版本台账";
  if (i.version_source === "registered") return "已登记的版本";
  return "历史登记值";
}

/** 产品线字段（逗号、顿号分隔，BI 写法统一） */
export { splitList as splitProducts } from "../tasks/api";
