// 提交升级：技术支持在会话里提（会话没接进工作台的客户在「升级申请」页直接提）→ BI 运维审批并排期 → 工作台在旧系统建一条 BI 运维任务 → 进度读回来、通知到人。
// 只对 BI 组、BI 运维组（和管理员）开放；接口都在 /api/upgrades。
import { call, post, type Channel } from "../api";
import { afterChat } from "../chatFirst";

export type UpgradeStatus = "pending" | "rejected" | "withdrawn" | "approved";
/** 后端按申请状态和旧系统进度算好的阶段，网页只显示 */
export type UpgradeStage = "待审批" | "已退回" | "已撤回" | "待排期" | "已排期" | "执行中" | "待验证" | "已完成" | "暂停" | "回滚" | "已取消" | string;

export interface UpgradeEvent {
  kind: string;
  text: string;
  actor_name: string | null;
  at: string;
}

/** 申请里技术支持填（或改）的部分 */
export interface UpgradeForm {
  /** 会话里提的带渠道和群；不经会话直接提的为 null 和空串 */
  channel: Channel | null;
  group_id: string;
  customer_name: string;
  customer_id: number;
  environment: string;
  customer_env_id: number;
  environment_instance_id: number;
  environment_name: string;
  business_line: string;
  system_name: string;
  current_version: string;
  target_version: string;
  detail: string;
  customer_quote: string;
  source_message_ids: string[];
  expected_time_note: string;
  expected_start: string | null;
  expected_end: string | null;
  script_upgrade: string;
  risk_level: string;
  risk_control: string;
  impact_scope: string;
  execute_steps: string;
  rollback_condition: string;
  rollback_plan: string;
  verify_method: string;
  /** 审批人：默认按客户运维负责人、组长自动定，申请人可以换成 BI 运维组别的人 */
  approver_id?: string | null;
}

export interface Upgrade extends UpgradeForm {
  id: string;
  number: string;
  group_name: string | null;
  applicant_id: string | null;
  applicant_name: string;
  approver_id: string | null;
  approver_name: string | null;
  status: UpgradeStatus;
  stage: UpgradeStage;
  reject_reason: string | null;
  decided_by_name: string | null;
  decided_at: string | null;
  change_id: number | null;
  change_code: string | null;
  change_status: string | null;
  change_progress: string | null;
  plan_start: string | null;
  plan_end: string | null;
  executors: string[];
  synced_at: string | null;
  sync_error: string | null;
  created_at: string;
  updated_at: string;
  can_edit: boolean;
  can_withdraw: boolean;
  can_approve: boolean;
  can_verify: boolean;
  events?: UpgradeEvent[];
}

export interface UpgradeAccess {
  allowed: boolean;
  can_approve: boolean;
  pending_count: number;
  group_ok: boolean;
}

export interface UpgradePrefill {
  group_name: string | null;
  customer: string | null;
  customer_candidates: string[];
  quote: string;
  source_message_ids: string[];
  ops_owner: string | null;
  approver: { id: string; name: string } | null;
  /** 客户档案（售后系统任务表）登记的有数BI 各环境版本，没核实过 */
  profile_versions?: { environment: string; version: string }[];
  alerts: string[];
  ai: {
    target_version: string;
    expected_time_note: string;
    expected_start: string | null;
    expected_end: string | null;
    detail: string;
    risk_level: string;
    script_upgrade: string;
  };
  ai_error: string | null;
}

const q = (params: Record<string, string | undefined>) => {
  const s = new URLSearchParams(Object.entries(params).filter((e): e is [string, string] => !!e[1])).toString();
  return s ? `?${s}` : "";
};

export const fetchUpgradeAccess = (channel?: Channel, groupId?: string) =>
  (channel && groupId ? afterChat(channel, groupId) : Promise.resolve()).then(() =>
    call<UpgradeAccess>(`/api/upgrades/access${q({ channel, group_id: groupId })}`));
export const prefillUpgrade = (channel: Channel, groupId: string, messageIds: string[]) =>
  post<UpgradePrefill>("/api/upgrades/prefill", { channel, group_id: groupId, message_ids: messageIds });
export interface Approvers {
  /** BI 运维组的人，提交时可以换成其中任何一位 */
  members: { id: string; name: string }[];
  /** 按这家客户自动定的审批人 */
  auto: { id: string; name: string } | null;
  /** auto 是任务表里的运维负责人（否则是运维组长兜底） */
  from_owner: boolean | null;
}
export const fetchApprovers = (channel: Channel | null, groupId: string, customer: string) =>
  call<Approvers>(`/api/upgrades/approvers${q({ channel: channel ?? undefined, group_id: groupId || undefined, customer })}`);
/** 直接提（或改了客户）时按客户名从客户档案带出的：有数BI 各环境版本、维保提醒、运维负责人 */
export interface CustomerInfo {
  /** 对上的客户档案名（可能是全称）；没对上为 null */
  customer: string | null;
  ops_owner: string | null;
  profile_versions: { environment: string; version: string }[];
  alerts: string[];
}
export const fetchCustomerInfo = (name: string) => call<CustomerInfo>(`/api/upgrades/customer-info${q({ name })}`);
export const createUpgrade = (body: UpgradeForm) => post<Upgrade>("/api/upgrades", body);
export const updateUpgrade = (id: string, body: UpgradeForm) =>
  call<Upgrade>(`/api/upgrades/${id}`, { method: "PUT", body: JSON.stringify(body) });
export const listUpgrades = (scope: "mine" | "approve" | "all", group?: { channel: Channel; group_id: string }) =>
  call<Upgrade[]>(`/api/upgrades${q({ scope, channel: group?.channel, group_id: group?.group_id })}`);
export const fetchUpgrade = (id: string) => call<Upgrade>(`/api/upgrades/${id}`);
export const refreshUpgrade = (id: string) => post<Upgrade>(`/api/upgrades/${id}/refresh`);
export const withdrawUpgrade = (id: string) => post<Upgrade>(`/api/upgrades/${id}/withdraw`);
export const rejectUpgrade = (id: string, reason: string) => post<Upgrade>(`/api/upgrades/${id}/reject`, { reason });
export const approveUpgrade = (id: string, body: { plan_start_time: string; plan_end_time: string; executors: string[]; time_note: string }) =>
  post<Upgrade>(`/api/upgrades/${id}/approve`, body);
export const verifyUpgrade = (id: string, note: string) => post<Upgrade>(`/api/upgrades/${id}/verify`, { note });

/* ---------- 口径 ---------- */

/** 执行方案四项：照近半年 BI 运维任务里大家实际的写法预填 */
export const STANDARD_PLAN = {
  execute_steps: "标准升级",
  rollback_condition: "功能不可用",
  rollback_plan: "标准回滚方案",
  verify_method: "技术支持验证功能，运维保证服务状态",
};

/** 结束了的阶段：不再挂在会话里提醒 */
export const DONE_STAGES = ["已撤回", "已完成", "回滚", "已取消"];
export const isOpen = (u: Pick<Upgrade, "stage">) => !DONE_STAGES.includes(u.stage);

/** 阶段的颜色：等别人的、进行中的、做完的、出问题的 */
export function stageTone(stage: UpgradeStage): "wait" | "plan" | "run" | "ok" | "bad" | "off" {
  if (stage === "待审批" || stage === "待验证") return "wait";
  if (stage === "已排期") return "plan";
  if (stage === "执行中") return "run";
  if (stage === "已完成") return "ok";
  if (stage === "已退回" || stage === "待排期" || stage === "回滚" || stage === "暂停") return "bad";
  return "off";
}

/** 北京时间「12-13 21:00」 */
export function shortTime(iso?: string | null) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  // sv-SE 给的是「2026-12-13 21:00」，去掉年份
  return d.toLocaleString("sv-SE", { timeZone: "Asia/Shanghai", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }).slice(5);
}

/** 计划窗口「12-13 21:00–24:00」：同一天只写一次日期，结束在次日零点写 24:00 */
export function planWindow(start?: string | null, end?: string | null) {
  const a = shortTime(start),
    b = shortTime(end);
  if (!a) return "";
  if (!b) return a;
  const [ad, at] = a.split(" "),
    [bd, bt] = b.split(" ");
  if (ad === bd) return `${ad} ${at}–${bt}`;
  if (bt === "00:00" && end && start && new Date(end).getTime() - new Date(start).getTime() <= 24 * 3600_000) return `${ad} ${at}–24:00`;
  return `${a} – ${b}`;
}

/** 给客户的话：排上期、做完时放进回复框，同事看过再发 */
export function customerNotice(u: Upgrade): string {
  const ver = u.target_version ? ` ${u.target_version}` : "";
  if (u.stage === "已排期" && u.plan_start)
    return `您好，这次有数BI升级${ver ? `（升到${ver}）` : ""}已经排在 ${planWindow(u.plan_start, u.plan_end)}，升级期间系统会暂停使用，请提前安排好。做完我这边会第一时间通知您，一起验证一下。`;
  if (u.stage === "待验证")
    return `您好，有数BI已经升级到${ver || "新版本"}，麻烦您这边看一下常用的报表、仪表板和之前反馈的问题，有任何不对随时告诉我。`;
  if (u.stage === "已完成") return `您好，这次有数BI升级已经全部完成，当前版本${ver || "已更新"}。后面用的时候有问题随时找我们。`;
  return "";
}
