// 会话里「提交升级」的弹窗：群、客户资料、任务表、聊天里能带出的都带出，技术支持补目标版本、原因这些，提交给 BI 运维审批。
// 被退回的申请也用它改了再提。
// 会话没接进工作台的客户（12-15）：在「升级申请」页（或客户资料、工单里）不带群直接提，选好客户后环境、版本、审批人照样带出。
import { useEffect, useMemo, useRef, useState } from "react";
import type { Channel } from "../api";
import Modal from "../portal/duty/Modal";
import HelpVideoLink from "../help/HelpVideoLink";
import { envLabel, listCustomers, normProduct, type InstanceSummary, type ProductSummary } from "../portal/customers/api";
import { fmtDateTime } from "../portal/api";
import { RISK_LABELS, fetchSchedule, versionText, type Inventory } from "../portal/changes/api";
import {
  STANDARD_PLAN,
  createUpgrade,
  fetchApprovers,
  fetchCustomerInfo,
  prefillUpgrade,
  type Approvers,
  type CustomerInfo,
  updateUpgrade,
  type Upgrade,
  type UpgradeForm,
  type UpgradePrefill,
} from "./api";
import "../tickets/tickets.css";
import "../portal/portal.css";
import "../portal/duty/duty.css";
import "../portal/changes/changes.css";
import "./upgrades.css";

const ENVIRONMENTS = ["生产环境", "测试环境", "灾备环境"];

type Candidate = InstanceSummary & { customer_env_id: number; customer_id: number };

/** 这家客户有数BI下没归档的具体环境 */
function candidatesOf(details: ProductSummary[]): Candidate[] {
  const found = new Map<number, Candidate>();
  for (const d of details)
    for (const i of d.workspace?.instances ?? []) if (!i.archived) found.set(i.id, { ...i, customer_env_id: d.id, customer_id: d.customer_id });
  return [...found.values()];
}

/** 环境里已确认的版本 */
const confirmedVersion = (c?: Candidate) => (c?.bi_version?.status === "confirmed" && c.bi_version.version ? c.bi_version.version : "");

/** 当前版本的出处：客户资料里登记的环境大多没确认版本，再看版本台账（BI运维任务做完的记录），最后看客户档案 */
type Known = { environment: string; version: string; note: string; date: string };
const BOARD_ENV: Record<string, string> = { 生产: "生产环境", 测试: "测试环境", 灾备: "灾备环境", 未标注: "" };
const BASIS_TEXT: Record<string, string> = { 已完成记录: "升级完成", 完成待核实: "升级完成，版本待核实", 变更前登记: "升级前登记的版本" };

function knownVersions(name: string, ids: Set<number>, inventory: Inventory[], profile: { environment: string; version: string }[]): Known[] {
  const out: Known[] = [];
  for (const i of inventory) {
    const env = BOARD_ENV[i.environment];
    const version = versionText(i.version);
    if (env === undefined || version === "待核实") continue;
    if (i.customer !== name && !ids.has(i.evidence?.customer_id)) continue;
    const date = i.date?.slice(0, 10) ?? "";
    out.push({ environment: env, version, date, note: `版本台账：${i.rawName}${date ? ` ${date.slice(5)}` : ""} ${BASIS_TEXT[i.basis] ?? i.basis}` });
  }
  out.sort((a, b) => b.date.localeCompare(a.date));
  for (const p of profile) out.push({ environment: p.environment, version: p.version, date: "", note: "客户档案：售后系统登记的，没核实过" });
  return out;
}

/** 这个环境用哪条：台账里标了这个环境的 > 台账里没标环境的（只给生产）> 客户档案 */
function pickVersion(known: Known[], env: string): Known | undefined {
  const board = known.filter((k) => k.date);
  return (
    board.find((k) => k.environment === env) ??
    (env === "生产环境" ? board.find((k) => !k.environment) : undefined) ??
    known.find((k) => !k.date && k.environment === env)
  );
}

function emptyForm(channel: Channel | null, groupId: string): UpgradeForm {
  return {
    channel,
    group_id: groupId,
    customer_name: "",
    customer_id: 0,
    environment: "",
    customer_env_id: 0,
    environment_instance_id: 0,
    environment_name: "",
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
  };
}

const formOf = (u: Upgrade): UpgradeForm => ({
  channel: u.channel,
  group_id: u.group_id,
  customer_name: u.customer_name,
  customer_id: u.customer_id,
  environment: u.environment,
  customer_env_id: u.customer_env_id,
  environment_instance_id: u.environment_instance_id,
  environment_name: u.environment_name,
  business_line: u.business_line,
  system_name: u.system_name,
  current_version: u.current_version,
  target_version: u.target_version,
  detail: u.detail,
  customer_quote: u.customer_quote,
  source_message_ids: u.source_message_ids,
  expected_time_note: u.expected_time_note,
  expected_start: u.expected_start,
  expected_end: u.expected_end,
  script_upgrade: u.script_upgrade,
  risk_level: u.risk_level,
  risk_control: u.risk_control,
  impact_scope: u.impact_scope,
  execute_steps: u.execute_steps,
  rollback_condition: u.rollback_condition,
  rollback_plan: u.rollback_plan,
  verify_method: u.verify_method,
  approver_id: u.approver_id,
});

function check(f: UpgradeForm): string {
  if (!f.customer_name.trim()) return "请填写客户";
  if (!ENVIRONMENTS.includes(f.environment)) return "请选择生产、测试或灾备环境";
  if (!f.current_version.trim()) return "请填写当前版本（客户资料和版本台账里都没查到，要问一下运维或客户）";
  if (!f.target_version.trim()) return "请填写要升到哪个版本";
  if (!f.script_upgrade) return "请确认是否升级脚本";
  if (!f.detail.trim()) return "请写一句为什么升、改什么";
  if (!f.execute_steps.trim() || !f.rollback_condition.trim() || !f.rollback_plan.trim() || !f.verify_method.trim())
    return "执行方案的四项都要有内容（一般用预填的就行）";
  if (f.risk_level === "high" && !f.risk_control.trim()) return "高风险要写风险控制措施";
  return "";
}

const NO_MESSAGES: string[] = [];

/** 一次按环境提了几条时，提示里先说清楚：「测试、生产两个环境各一条，」 */
export function upgradeCount(all: Upgrade[]): string {
  return all.length > 1 ? `${all.map((u) => u.environment.replace("环境", "")).join("、")}${all.length === 2 ? "两" : all.length}个环境各一条，` : "";
}

type DialogProps = {
  /** 会话里提的群；不传就是不经会话直接提 */
  channel?: Channel | null;
  groupId?: string;
  /** 会话里选中的这一轮消息（客户原话从这里取） */
  messageIds?: string[];
  /** 直接提时先填上的：客户资料、工单里点进来带的客户和来由 */
  seed?: { customer_name?: string; customer_quote?: string };
  /** 改被退回的申请 */
  editing?: Upgrade | null;
  onClose: () => void;
  /** 新提时勾了几个环境就按环境各建一条（泡泡 #79）：u 是第一条，all 是这次建的全部 */
  onDone: (u: Upgrade, all: Upgrade[]) => void;
};

type ManualDraft = Partial<UpgradeForm>;

export default function UpgradeDialog(props: DialogProps) {
  // 只在本次弹窗内保存手写值。跨群、跨渠道、改申请及不同来源消息均使用独立实例。
  const drafts = useRef(new Map<string, ManualDraft>());
  const source = JSON.stringify([props.channel, props.groupId, props.editing?.id, [...new Set(props.messageIds)].sort()]);
  return <SourceDialog key={source} {...props} manual={drafts.current.get(source)}
    remember={values => drafts.current.set(source, values)} />;
}

function SourceDialog({
  channel = null, groupId = "", messageIds = NO_MESSAGES, seed, editing, onClose, onDone, manual, remember,
}: DialogProps & { manual?: ManualDraft; remember: (values: ManualDraft) => void }) {

  // 直接提：不带群（新提时没传群，或改的是直接提的那条）
  const direct = editing ? !editing.channel : !channel || !groupId;
  const [form, setForm] = useState<UpgradeForm>(() =>
    editing
      ? formOf(editing)
      : {
          ...emptyForm(direct ? null : channel, direct ? "" : groupId),
          customer_name: seed?.customer_name?.trim() ?? "",
          customer_quote: seed?.customer_quote ?? "",
          ...manual,
        },
  );
  const [prefill, setPrefill] = useState<UpgradePrefill | null>(null);
  const [loading, setLoading] = useState(!editing && !direct);
  const [details, setDetails] = useState<ProductSummary[]>([]);
  const [inventory, setInventory] = useState<Inventory[]>([]);
  const [envError, setEnvError] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [planOpen, setPlanOpen] = useState(false);
  const [approvers, setApprovers] = useState<Approvers | null>(null);
  const touched = useRef(new Set(Object.keys(manual ?? {}) as (keyof UpgradeForm)[]));
  const written = useRef<ManualDraft>(manual ?? {});
  const patch = (p: Partial<UpgradeForm>, user = true) => {
    if (user) {
      for (const k of Object.keys(p)) touched.current.add(k as keyof UpgradeForm);
      if (!editing && !direct) {
        // 只恢复预填可能覆盖的人工字段，环境、审批人等依当前权限重新加载。
        for (const key of ["customer_name", "customer_quote", "target_version", "expected_time_note",
          "expected_start", "expected_end", "detail", "risk_level", "risk_control", "script_upgrade"] as const) {
          if (key in p) written.current = { ...written.current, [key]: p[key] };
        }
        remember(written.current);
      }
    }
    setForm((prev) => ({ ...prev, ...p }));
  };
  const alertRef = useRef<HTMLParagraphElement>(null);
  useEffect(() => {
    if (error) alertRef.current?.scrollIntoView({ block: "nearest" });
  }, [error]);

  const initialMessages = useRef(messageIds);
  // 新提：取群对应的客户、客户原话、AI 读出来的目标版本和时间（直接提没有群，跳过）
  useEffect(() => {
    if (editing || direct || !channel) return;
    let gone = false;
    prefillUpgrade(channel, groupId, initialMessages.current)
      .then((p) => {
        if (gone) return;
        setPrefill(p);
        // 等待模型时允许手填。即使主动清空，也不能被晚到的草稿或失败默认值覆盖。
        const incoming: Partial<UpgradeForm> = {
          customer_name: p.customer ?? "",
          customer_quote: p.quote,
          source_message_ids: p.source_message_ids,
          target_version: p.ai.target_version,
          expected_time_note: p.ai.expected_time_note,
          expected_start: p.ai.expected_start,
          expected_end: p.ai.expected_end,
          detail: p.ai.detail,
          risk_level: p.ai.risk_level || "low",
          script_upgrade: p.ai.script_upgrade ?? "",
        };
        for (const key of touched.current) delete incoming[key];
        setForm((prev) => ({ ...prev, ...incoming }));
      })
      .catch((e: Error) => !gone && setError(`没能自动带出：${e.message}。可以手动填写。`))
      .finally(() => !gone && setLoading(false));
    return () => {
      gone = true;
    };
  }, [channel, groupId, editing, direct]);

  // 审批人（12-15 #32）：按填的客户自动定（客户的运维负责人，没有就运维组长），可以换成 BI 运维组别的人
  const customerKey = form.customer_name.trim();
  useEffect(() => {
    let gone = false;
    const t = window.setTimeout(() => {
      fetchApprovers(form.channel, form.group_id, customerKey)
        .then((a) => !gone && setApprovers(a))
        .catch(() => undefined); // 取不到就照旧只显示自动定的那位
    }, 400);
    return () => {
      gone = true;
      window.clearTimeout(t);
    };
  }, [form.channel, form.group_id, customerKey]);

  // 客户档案（任务表）里这家客户的版本、维保提醒：群带出的就是这家时用 prefill 的，直接提或改了客户时按名字取
  const [info, setInfo] = useState<{ name: string; data: CustomerInfo } | null>(null);
  const needInfo = !!customerKey && !loading && prefill?.customer !== customerKey;
  useEffect(() => {
    if (!needInfo) return;
    let gone = false;
    const t = window.setTimeout(() => {
      fetchCustomerInfo(customerKey)
        .then((data) => !gone && setInfo({ name: customerKey, data }))
        .catch(() => undefined); // 取不到就只看客户资料和版本台账
    }, 400);
    return () => {
      gone = true;
      window.clearTimeout(t);
    };
  }, [needInfo, customerKey]);
  const profileInfo = prefill?.customer === customerKey ? prefill : info?.name === customerKey ? info.data : null;

  // 客户名联想：自己在输入时，按名字查客户资料里的客户（直接提时群带不出客户，要从这里选全称）
  const [matches, setMatches] = useState<{ name: string; list: string[] } | null>(null);
  const typing = direct || touched.current.has("customer_name");
  useEffect(() => {
    if (!typing || !customerKey) return;
    let gone = false;
    const t = window.setTimeout(() => {
      listCustomers({ customer_name: customerKey }, 1, 30)
        .then((d) => !gone && setMatches({ name: customerKey, list: [...new Set((d?.items ?? []).map((r) => r.customer_name))] }))
        .catch(() => undefined);
    }, 300);
    return () => {
      gone = true;
      window.clearTimeout(t);
    };
  }, [typing, customerKey]);
  const suggestions = [...new Set([...(prefill?.customer_candidates ?? []), ...(matches?.list ?? [])])];
  // 输入的名字客户资料里没有，但有名字相近的：提示从下拉里选全称（不然带不出环境和版本）
  const notExact = direct && matches?.name === customerKey && !matches.list.includes(customerKey) ? matches.list : null;
  useEffect(() => {
    if (!approvers || touched.current.has("approver_id")) return;
    // 改申请、没退回、客户没改：审批人不动；其余按客户自动定的那位
    const keep = editing && editing.status !== "rejected" && customerKey === editing.customer_name.trim();
    setForm((prev) => ({ ...prev, approver_id: keep ? editing.approver_id : approvers.auto?.id ?? null }));
  }, [approvers, editing, customerKey]);

  // 版本台账（排期与版本看板）：客户资料里没确认版本时从这里找
  useEffect(() => {
    let gone = false;
    fetchSchedule()
      .then((d) => !gone && setInventory(d.inventory ?? []))
      .catch(() => undefined);
    return () => {
      gone = true;
    };
  }, []);

  // 选了客户就读这家客户的有数BI环境（旧系统客户资料）
  useEffect(() => {
    let gone = false;
    setDetails([]);
    setEnvError("");
    const name = form.customer_name.trim();
    if (!name) return;
    const timer = setTimeout(async () => {
      try {
        const d = await listCustomers({ customer_name: name, product_type: "有数BI" }, 1, 100);
        const list = (d?.items ?? [])
          .filter((row) => row.customer_name === name)
          .flatMap((row) => (row.details ?? []).filter((x) => normProduct(x.product_type) === "有数BI"));
        if (!gone) setDetails(list);
      } catch {
        if (!gone) setEnvError("客户资料里的环境暂时读不到，环境和版本可以手动填。");
      }
    }, 300);
    return () => {
      gone = true;
      clearTimeout(timer);
    };
  }, [form.customer_name]);

  const all = useMemo(() => candidatesOf(details), [details]);
  const envTypes = useMemo(() => ENVIRONMENTS.filter((e) => all.some((c) => envLabel(c.environment_type) === e)), [all]);
  const candidates = useMemo(() => all.filter((c) => envLabel(c.environment_type) === form.environment), [all, form.environment]);
  const selected = candidates.find((c) => c.id === form.environment_instance_id);

  // 环境类型：没选过时，只有一种就用它，有生产就先放生产
  useEffect(() => {
    if (form.environment || !envTypes.length) return;
    patch({ environment: envTypes.length === 1 ? envTypes[0] : envTypes.includes("生产环境") ? "生产环境" : envTypes[0] }, false);
  }, [envTypes, form.environment]);

  // 具体环境：只有一套就选上
  useEffect(() => {
    const c = selected || (candidates.length === 1 ? candidates[0] : undefined);
    if (!c) {
      if (form.environment_instance_id && !selected && all.length) patch({ environment_instance_id: 0, customer_env_id: 0, environment_name: "", business_line: "" }, false);
      return;
    }
    if (form.environment_instance_id !== c.id || form.customer_id !== c.customer_id)
      patch({ environment_instance_id: c.id, customer_env_id: c.customer_env_id, customer_id: c.customer_id, environment_name: c.name, business_line: c.business_line || "" }, false);
  }, [selected, candidates, all.length]);

  // 当前版本：环境里已确认的 > 版本台账 > 客户档案；技术支持改过的不再动
  const known = useMemo(() => {
    const name = form.customer_name.trim();
    if (!name) return [];
    const ids = new Set(details.map((d) => d.customer_id).filter((id) => id > 0));
    return knownVersions(name, ids, inventory, profileInfo?.profile_versions ?? []);
  }, [form.customer_name, details, inventory, profileInfo]);
  const instance = selected || (candidates.length === 1 ? candidates[0] : undefined);
  const confirmed = confirmedVersion(instance);
  const fallback = confirmed || !form.environment ? undefined : pickVersion(known, form.environment);
  const autoVersion = confirmed || fallback?.version || "";
  useEffect(() => {
    if (touched.current.has("current_version") || (editing && form.current_version)) return;
    if (form.current_version !== autoVersion) patch({ current_version: autoVersion }, false);
  }, [autoVersion]);

  const verNote = instance?.bi_version;
  const others = [...new Set(known.filter((k) => k.environment && k.environment !== form.environment).map((k) => k.environment))].map(
    (env) => pickVersion(known, env)!,
  );
  const planned = verNote?.planned_version;

  // 同时升级别的环境（泡泡 #79 姜瑜：测试、生产常常一起升）：每个环境各建一条申请，分别审批、排期。
  // 上面的格子是第一个勾的环境；另勾的环境在下面各有一行，具体环境、当前版本照同样的规则带出。
  const [extra, setExtra] = useState<string[]>([]);
  const [extraPick, setExtraPick] = useState<Record<string, number>>({});
  const [extraVer, setExtraVer] = useState<Record<string, string>>({});
  const submitted = useRef<Upgrade[]>([]);
  const extraRows = extra.map((env) => {
    const list = all.filter((c) => envLabel(c.environment_type) === env);
    const inst = list.find((c) => c.id === extraPick[env]) ?? (list.length === 1 ? list[0] : undefined);
    const auto = confirmedVersion(inst) || pickVersion(known, env)?.version || "";
    return { env, list, inst, auto, version: extraVer[env] ?? auto };
  });
  const chosenEnvs = form.environment ? [form.environment, ...extra] : extra;
  const toggleEnv = (env: string, on: boolean) => {
    if (on) {
      if (!form.environment) patch({ environment: env, environment_instance_id: 0, customer_env_id: 0, environment_name: "", business_line: "" });
      else if (env !== form.environment && !extra.includes(env)) setExtra([...extra, env]);
      return;
    }
    if (env !== form.environment) return setExtra(extra.filter((e) => e !== env));
    // 去掉上面那个：下面第一个顶上去
    const [next, ...rest] = extra;
    touched.current.delete("current_version");
    patch({ environment: next ?? "", environment_instance_id: 0, customer_env_id: 0, environment_name: "", business_line: "" });
    setExtra(rest);
  };

  const submit = async () => {
    if (busy) return;
    const err = check(form);
    if (err) return setError(err);
    const missing = extraRows.find((r) => (r.list.length > 1 && !r.inst) || !r.version.trim());
    if (missing)
      return setError(missing.list.length > 1 && !missing.inst ? `${missing.env}有 ${missing.list.length} 套，选一套` : `请填写${missing.env}的当前版本`);
    setError("");
    setBusy(true);
    // 没换审批人就不传，后端照原来的规则定（退回重提时重新算、改申请时不动）
    const body = { ...form, approver_id: touched.current.has("approver_id") ? form.approver_id : null };
    if (editing) {
      try {
        const u = await updateUpgrade(editing.id, body);
        onDone(u, [u]);
      } catch (e) {
        setError(`没提交成功：${(e as Error).message}`);
      } finally {
        setBusy(false);
      }
      return;
    }
    const targets: UpgradeForm[] = [
      body,
      ...extraRows.map((r) => ({
        ...body,
        environment: r.env,
        environment_instance_id: r.inst?.id ?? 0,
        customer_env_id: r.inst?.customer_env_id ?? 0,
        customer_id: r.inst?.customer_id ?? body.customer_id,
        environment_name: r.inst?.name ?? "",
        business_line: r.inst?.business_line || "",
        current_version: r.version.trim(),
      })),
    ];
    // 上次中途失败时已经建好的环境不再建
    const done = submitted.current;
    for (const t of targets) {
      if (done.some((u) => u.environment === t.environment)) continue;
      try {
        done.push(await createUpgrade(t));
      } catch (e) {
        setBusy(false);
        const ok = done.map((u) => u.environment).join("、");
        return setError(`${ok ? `${ok}已经提交了；` : ""}${t.environment}没提交成功：${(e as Error).message}${ok ? "。再点提交只提没成功的" : ""}`);
      }
    }
    setBusy(false);
    onDone(done[0], [...done]);
  };

  const autoApprover = approvers?.auto ?? null;
  const approverOptions = useMemo(() => {
    const list = [...(approvers?.members ?? [])];
    // 原来的审批人后来调出了运维组：也留在选项里，免得一打开就变了
    if (editing?.approver_id && !list.some((m) => m.id === editing.approver_id))
      list.unshift({ id: editing.approver_id, name: editing.approver_name ?? "原审批人" });
    if (autoApprover && !list.some((m) => m.id === autoApprover.id)) list.unshift(autoApprover);
    return list;
  }, [approvers, editing, autoApprover]);
  const approver = approverOptions.find((m) => m.id === form.approver_id)?.name ?? editing?.approver_name ?? prefill?.approver?.name;
  const resubmit = editing?.status === "rejected";
  const alerts = profileInfo?.alerts ?? [];
  const opsOwner = profileInfo?.ops_owner ?? prefill?.ops_owner;

  return (
    <Modal
      title={editing ? (resubmit ? "修改后重新提交" : "修改升级申请") : direct ? "新建升级申请" : "提交升级申请"}
      description={
        direct
          ? "不经过会话直接提，适合会话还没接进工作台的客户。提交后发给 BI 运维审批；通过并排期后会在「BI运维任务」里生成一条任务，进度在「升级申请」里看，也会泡泡通知你。"
          : "提交后发给 BI 运维审批；运维通过并排期后，会在「BI运维任务」里生成一条任务，进度会回到这个会话。"
      }
      size="3xl"
      busy={busy}
      onClose={onClose}
      aside={<HelpVideoLink topic="upgrade" />}
      footer={
        <>
          <span role="status" className="bc-foot-status">
            {approver ? `审批人：${approver}（BI 运维组其他人也能批）` : "BI 运维组的人都能批"}
          </span>
          <button type="button" className="tk-btn" disabled={busy} onClick={onClose}>
            取消
          </button>
          <button type="button" className="tk-btn primary" disabled={busy || loading} onClick={submit}>
            {busy ? "提交中…" : resubmit ? "重新提交给运维" : editing ? "保存修改" : chosenEnvs.length > 1 ? `提交 ${chosenEnvs.length} 条给运维审批` : "提交给运维审批"}
          </button>
        </>
      }
    >
      {error && (
        <p ref={alertRef} role="alert" className="dt-err bc-gap">
          {error}
        </p>
      )}
      {resubmit && editing?.reject_reason && (
        <p className="ug-note bad bc-gap">
          {editing.decided_by_name ?? "运维"}退回的原因：{editing.reject_reason}
        </p>
      )}
      <fieldset disabled={busy} className="bc-form">
        <section aria-label="客户和环境">
          <h4 className="ug-sec">
            客户和环境 <span className="ug-tag auto">{direct ? "选好客户自动带出" : "自动带出"}</span>
            {loading && <span className="ug-loading">正在从群、客户资料和聊天里带出…</span>}
          </h4>
          <div className="bc-grid">
            <label className="dt-field">
              <span>客户 *</span>
              <input
                type="text"
                list="ug-customers"
                value={form.customer_name}
                placeholder={direct ? "输入客户名，从下拉里选" : "群还没对上客户时手动填"}
                autoFocus={direct && !form.customer_name}
                className={prefill?.customer && form.customer_name === prefill.customer ? "ug-auto" : ""}
                onChange={(e) => {
                  patch({ customer_name: e.target.value, customer_id: 0, environment: "", environment_instance_id: 0, customer_env_id: 0, environment_name: "", business_line: "" });
                  setExtra([]); // 换了客户，环境重新带出
                }}
              />
              <datalist id="ug-customers">
                {suggestions.map((c) => (
                  <option key={c} value={c} />
                ))}
              </datalist>
              {notExact && (
                <small className="ug-hint">
                  {notExact.length ? `客户资料里没有叫「${customerKey}」的，从下拉里选全称才带得出环境和版本` : "客户资料里没查到这家客户，环境和版本要手动填"}
                </small>
              )}
            </label>
            {!editing ? (
              <div className="dt-field" role="group" aria-label="环境类型">
                <span>环境类型 *（可多选，每个环境各提一条）</span>
                <div className="ug-envs">
                  {ENVIRONMENTS.map((e) => (
                    <label key={e} className={`ug-env${chosenEnvs.includes(e) ? " on" : ""}`}>
                      <input type="checkbox" checked={chosenEnvs.includes(e)} onChange={(ev) => toggleEnv(e, ev.target.checked)} />
                      {e.replace("环境", "")}
                      {all.length && !envTypes.includes(e) ? <small>客户资料里没有</small> : null}
                    </label>
                  ))}
                </div>
              </div>
            ) : (
            <label className="dt-field">
              <span>环境类型 *</span>
              <select
                value={form.environment}
                className={form.environment && !touched.current.has("environment") ? "ug-auto" : ""}
                onChange={(e) => patch({ environment: e.target.value, environment_instance_id: 0, customer_env_id: 0, environment_name: "", business_line: "" })}
              >
                <option value="">请选择生产、测试或灾备环境</option>
                {ENVIRONMENTS.map((e) => (
                  <option key={e} value={e}>
                    {e}
                    {all.length && !envTypes.includes(e) ? "（客户资料里没有）" : ""}
                  </option>
                ))}
              </select>
            </label>
            )}
            {candidates.length > 1 && (
              <label className="dt-field">
                <span>具体环境 *</span>
                <select
                  value={form.environment_instance_id || ""}
                  onChange={(e) => {
                    touched.current.delete("current_version");
                    const c = candidates.find((x) => x.id === Number(e.target.value));
                    patch({ environment_instance_id: c?.id ?? 0 }, false);
                  }}
                >
                  <option value="">这家客户有 {candidates.length} 套{form.environment}，选一套</option>
                  {candidates.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.name}
                      {c.business_line ? ` · ${c.business_line}` : ""}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <label className="dt-field">
              <span>当前版本 *</span>
              <input
                type="text"
                value={form.current_version}
                className={form.current_version && !touched.current.has("current_version") ? "ug-auto" : ""}
                placeholder={form.environment ? "没查到版本记录，问一下运维或客户" : "先选环境类型"}
                onChange={(e) => patch({ current_version: e.target.value })}
              />
              {confirmed && verNote && form.current_version === confirmed ? (
                <small className="ug-hint">
                  客户资料：{verNote.basis || "已确认版本"}
                  {verNote.source_at ? ` · ${fmtDateTime(verNote.source_at).slice(0, 10)}` : ""}
                </small>
              ) : fallback && form.current_version === fallback.version ? (
                <small className="ug-hint">
                  {fallback.note}
                  {fallback.date && !fallback.environment ? "（台账里没标环境，按生产带出）" : ""}
                </small>
              ) : null}
              {!confirmed && !fallback && others.length > 0 && (
                <small className="ug-hint">
                  {form.environment ? `${form.environment}没查到版本记录；其他环境：` : "查到的版本："}
                  {others.map((k) => `${k.environment} ${k.version}`).join("、")}
                  {form.environment ? "" : "，选好环境就带出"}
                </small>
              )}
            </label>
            <div className="dt-field">
              <span>审批人 / 申请人</span>
              {approverOptions.length > 0 ? (
                <div className="ug-approver">
                  <select
                    aria-label="审批人"
                    title="默认按客户的运维负责人定，没有就是运维组长；可以换成这个客户实际对接的运维同事，提醒会发给选的人"
                    value={form.approver_id ?? ""}
                    className={!touched.current.has("approver_id") ? "ug-auto" : ""}
                    onChange={(e) => patch({ approver_id: e.target.value || null })}
                  >
                    {!form.approver_id && <option value="">BI 运维组（谁都能批）</option>}
                    {approverOptions.map((m) => (
                      <option key={m.id} value={m.id}>
                        {m.name}
                        {autoApprover?.id === m.id
                          ? approvers?.from_owner
                            ? "（任务表里的运维负责人）"
                            : "（默认：运维组长）"
                          : ""}
                      </option>
                    ))}
                  </select>
                  <span>/ 我</span>
                </div>
              ) : (
                <div className="ug-static ug-auto">
                  {approver ?? "BI 运维组"}
                  {opsOwner && opsOwner === approver ? <small>（任务表里的运维负责人）</small> : null} / 我
                </div>
              )}
            </div>
            <label className="dt-field bc-span2">
              <span>{direct ? "客户怎么说的" : "客户原话"}</span>
              <textarea
                rows={3}
                value={form.customer_quote}
                className={form.customer_quote && !touched.current.has("customer_quote") ? "ug-auto" : ""}
                placeholder={direct ? "客户在电话、邮件或别的群里提的要求，贴过来给运维参考（可不填）" : "这一轮里客户说的话，会带给运维看"}
                onChange={(e) => patch({ customer_quote: e.target.value })}
              />
            </label>
          </div>
          {extraRows.length > 0 && (
            <div className="ug-extra bc-gap-top" aria-label="一起提的其他环境">
              <p className="ug-hint">
                另外{extraRows.map((r) => r.env).join("、")}也{extraRows.length > 1 ? "各" : ""}提一条：目标版本、原因、时间、执行方案和上面一样，审批、排期各走各的
                {form.environment ? `（上面填的是${form.environment}）` : ""}
              </p>
              {extraRows.map((r) => (
                <div key={r.env} className="ug-extra-row">
                  <strong>{r.env}</strong>
                  {r.list.length > 1 ? (
                    <select
                      aria-label={`${r.env}选哪一套`}
                      value={r.inst?.id ?? ""}
                      onChange={(e) => {
                        setExtraPick({ ...extraPick, [r.env]: Number(e.target.value) });
                        setExtraVer(({ [r.env]: _, ...rest }) => rest); // 换了一套，版本重新带出
                      }}
                    >
                      <option value="">有 {r.list.length} 套，选一套</option>
                      {r.list.map((c) => (
                        <option key={c.id} value={c.id}>
                          {c.name}
                          {c.business_line ? ` · ${c.business_line}` : ""}
                        </option>
                      ))}
                    </select>
                  ) : (
                    <span className="ug-hint">{r.inst ? r.inst.name : "客户资料里没有这个环境"}</span>
                  )}
                  <label className="ug-extra-ver">
                    <span>当前版本 *</span>
                    <input
                      type="text"
                      value={r.version}
                      className={r.version && extraVer[r.env] === undefined ? "ug-auto" : ""}
                      placeholder="没查到，问一下运维或客户"
                      onChange={(e) => setExtraVer({ ...extraVer, [r.env]: e.target.value })}
                    />
                  </label>
                </div>
              ))}
            </div>
          )}
          {envError && <p className="ug-note bc-gap-top">{envError}</p>}
          {planned && (
            <p className="ug-note warn bc-gap-top">
              这套环境已经排了升级到 {planned}
              {verNote?.planned_at ? `（${fmtDateTime(verNote.planned_at).slice(0, 10)}）` : ""}，确认一下是不是同一件事，别重复提。
            </p>
          )}
          {alerts.map((a) => (
            <p key={a} className="ug-note warn bc-gap-top">
              {a}
            </p>
          ))}
        </section>

        <section aria-label="需要你补">
          <h4 className="ug-sec">
            需要你补 <span className="ug-tag fill">技术支持填</span>
            {prefill && !prefill.ai_error && <span className="ug-tag ai">AI 先写了草稿</span>}
            {prefill?.ai_error && <span className="ug-loading">AI 这次没读出来，请手动填</span>}
          </h4>
          <div className="bc-grid">
            <label className="dt-field">
              <span>目标版本 *</span>
              <input type="text" value={form.target_version} placeholder="如 6.15.0" onChange={(e) => patch({ target_version: e.target.value })} />
            </label>
            <label className="dt-field">
              <span>客户希望的时间</span>
              <input
                type="text"
                value={form.expected_time_note}
                placeholder="如 12-13（周六）晚上，运维排期时参考"
                onChange={(e) => patch({ expected_time_note: e.target.value, expected_start: null, expected_end: null })}
              />
            </label>
            <label className="dt-field bc-span2">
              <span>为什么升、改什么 *</span>
              <textarea rows={2} value={form.detail} placeholder="如 升级到 6.15.0，修复仪表板导出 Excel 丢格式" onChange={(e) => patch({ detail: e.target.value })} />
            </label>
            <label className="dt-field">
              <span>脚本升级</span>
              <select value={form.script_upgrade} onChange={(e) => patch({ script_upgrade: e.target.value })}>
                {!form.script_upgrade && <option value="">请确认是否升级脚本</option>}
                <option value="否">否</option>
                <option value="是">是</option>
              </select>
            </label>
            <label className="dt-field">
              <span>风险等级</span>
              <select value={form.risk_level} onChange={(e) => patch({ risk_level: e.target.value })}>
                {Object.entries(RISK_LABELS).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            {form.risk_level === "high" && (
              <label className="dt-field bc-span2">
                <span>风险控制措施 *</span>
                <textarea rows={2} value={form.risk_control} onChange={(e) => patch({ risk_control: e.target.value })} />
              </label>
            )}
          </div>
        </section>

        <section aria-label="执行方案" className="ug-plan">
          <button type="button" className="ug-plan-head" aria-expanded={planOpen} onClick={() => setPlanOpen((v) => !v)}>
            <b>执行方案</b>
            <span className="ug-tag gray">按团队现在的写法预填，一般不用改</span>
            <span className="ug-plan-sum">
              {planOpen ? "收起" : `${form.execute_steps} · ${form.rollback_plan} · ${form.verify_method}`}
            </span>
          </button>
          {planOpen && (
            <div className="bc-grid">
              {(
                [
                  ["execute_steps", "执行步骤"],
                  ["rollback_condition", "回滚条件"],
                  ["rollback_plan", "回滚方案"],
                  ["verify_method", "验证方法"],
                ] as const
              ).map(([k, label]) => (
                <label key={k} className="dt-field">
                  <span>{label} *</span>
                  <textarea rows={2} value={form[k]} onChange={(e) => patch({ [k]: e.target.value })} />
                </label>
              ))}
            </div>
          )}
        </section>
      </fieldset>
    </Modal>
  );
}
