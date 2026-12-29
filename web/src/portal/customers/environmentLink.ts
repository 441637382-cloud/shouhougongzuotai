import { fetchCustomerCard, type Channel, type CustomerCard } from "../../api";
import { normProduct, type CustomerRow, type ProductSummary, type Workspace } from "./api";

export type EnvironmentLink = {
  name: string; product: string; id: number; environmentId: number | null;
  choices?: number[];
  instanceKey?: string;
  source?: { channel: Channel; groupId: string; label: string };
};

export function validRecords(details: ProductSummary[], customerId: number) {
  return Number.isSafeInteger(customerId) && customerId > 0 && details.length > 0 &&
    details.every(d => d.customer_id === customerId && Number.isSafeInteger(d.id) && d.id > 0) &&
    new Set(details.map(d => d.id)).size === details.length;
}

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
  if (!validRecords(details, row.customer_id)) return;
  if (details.length > 1) {
    // 只允许进入选档页，不能从多档案中自动挑一条。
    return { row, environmentId: null, choices: details.map(d => d.id).sort((a, b) => a - b) };
  }
  const detail = details[0];
  // 轻量接口不含 workspace，进入资料页后必须再确认确已登记，避免直接进入新建表单。
  if (requireRegistered && detail.workspace?.registered !== true) return;
  return { row, environmentId: detail.id };
}

type InstanceIdentity = { id: number; environment_type: string; archived: boolean };

// 列表的 registered 表示有实例，详情的 registered 表示资料已填。
// 仅允许稳定编号、环境类型和归档状态完全一致的已有实例。不能用名称或默认占位补证。
function instanceKey(instances?: InstanceIdentity[]) {
  if (!Array.isArray(instances) || !instances.length ||
      !instances.every(i => i && Number.isSafeInteger(i.id) && i.id > 0 &&
        typeof i.environment_type === "string" && i.environment_type.trim() && typeof i.archived === "boolean") ||
      new Set(instances.map(i => i.id)).size !== instances.length || instances.every(i => i.archived)) return;
  return JSON.stringify([...instances].sort((a, b) => a.id - b.id)
    .map(i => [i.id, i.environment_type, i.archived]));
}

export function listedInstances(detail?: ProductSummary) {
  return detail?.workspace?.registered === true ? instanceKey(detail.workspace.instances) : undefined;
}

export function matchesWorkspace(link: EnvironmentLink, workspace: Workspace) {
  if (link.environmentId === null || workspace.customer_id !== link.id || workspace.customer_name !== link.name ||
      workspace.product_type !== link.product || workspace.customer_env_id !== link.environmentId) return false;
  if (workspace.registered === true) return true;
  return workspace.registered === false && !!link.instanceKey && instanceKey(workspace.instances) === link.instanceKey;
}

export async function verifyBinding(link: EnvironmentLink) {
  if (!link.source) return;
  const { channel, groupId, label } = link.source;
  const fresh = cardProduct(await fetchCustomerCard(channel, groupId), label);
  if (fresh?.name !== link.name || fresh.product !== link.product) throw new Error("客户关联已变化，请返回会话核对");
}
