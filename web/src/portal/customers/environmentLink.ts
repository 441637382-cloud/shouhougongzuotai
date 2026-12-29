import type { CustomerCard } from "../../api";
import { normProduct, type CustomerRow, type Workspace } from "./api";

export type EnvironmentLink = { name: string; product: string; id: number; environmentId: number };

function targetProduct(label: string) {
  return label === "数据中台" ? "数开平台" : label;
}

export function cardProduct(card: CustomerCard, label: string) {
  const name = card.link.customer?.trim();
  if (!name || name !== card.profile?.name || card.link.candidates.length || /[%_\\]/.test(name)) return;
  const product = targetProduct(label);
  if (product !== "数开平台" && product !== "有数BI") return;
  const matches = card.profile.environments.filter(e => targetProduct(e.product) === product);
  if (matches.length === 1 && matches[0].product === label) return { name, product };
}

// 两次定位都只认完整结果集、唯一同名客户及真实环境记录，服务任务本身不代表已登记环境。
export function environmentRow(rows: CustomerRow[], total: number, name: string, product: string, requireRegistered = false) {
  if (!name || rows.length !== total) return;
  const exact = rows.filter(r => r.customer_name.trim() === name);
  const row = exact[0];
  if (exact.length !== 1 || row.customer_name !== name || !Number.isSafeInteger(row.customer_id) || row.customer_id <= 0) return;
  const details = (row.details ?? []).filter(d => normProduct(d.product_type) === product);
  if (details.length !== 1) return;
  const detail = details[0];
  if (detail.customer_id !== row.customer_id || !Number.isSafeInteger(detail.id) || detail.id <= 0) return;
  // 轻量接口不含 workspace，进入资料页后必须再确认确已登记，避免直接进入新建表单。
  if (requireRegistered && detail.workspace?.registered !== true) return;
  return { row, environmentId: detail.id };
}

// 列表和详情是两次读取。登记被撤销或换成其他环境时，不能显示返回值或进入新建表单。
export function matchesWorkspace(link: EnvironmentLink, workspace: Workspace) {
  return workspace.registered === true && workspace.customer_id === link.id &&
    workspace.customer_name === link.name && workspace.product_type === link.product &&
    workspace.customer_env_id === link.environmentId;
}
