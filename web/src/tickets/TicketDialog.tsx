// 新建工单：会话里转工单、AI 建议建单、结束会话时建单、工单页新建都用这个弹窗
import { useEffect, useMemo, useState } from "react";
import { fetchGroups, fetchStaff, type Channel, type Group, type Staff } from "../api";
import {
  createTicket,
  fetchTicketOptions,
  prefillTicket,
  type CreateTicket,
  type TicketBrief,
  type TicketDetail,
  type TicketDraft,
  type TicketKind,
  type TicketOptions,
  type TicketSource,
} from "./api";
import { FileChips, PASTE_HINT, useDropFiles, usePasteFiles, useTicketUpload } from "./files";
import { EpDialog, limitTip, missingSections, PriorityTag, SlaChip, StatusChip } from "./parts";
import HelpVideoLink from "../help/HelpVideoLink";

const TICKET_SECTIONS = ["场景", "环境与版本", "实际现象", "预期结果", "影响范围", "证据", "处理诉求"];
const ADVICE_SECTIONS = ["场景", "痛点", "期望效果", "收益", "验收标准"];
const template = (kind: TicketKind) =>
  (kind === "suggestion" ? ADVICE_SECTIONS : TICKET_SECTIONS).map((s) => `${s}：【待补充】`).join("\n");

const EMPTY: TicketDraft = {
  title: "",
  kind: "follow_up",
  priority: "P2",
  product: "",
  module: "",
  category: "",
  customer: "",
  customer_version: "",
  environment: "生产",
  body: template("follow_up"),
  missing: [],
  receipt: "",
  assignee: null,
  assignee_reason: "",
  channel: null,
  group_id: null,
  group_name: null,
  source_message_ids: [],
  attachment_ids: [],
  attachments: [],
  hidden_attachments: [],
  duplicates: [],
};

export interface TicketDone {
  ticket: TicketDetail;
  /** 给客户的回执草稿（会话里建单时放进输入框，同事看过按发送才发） */
  receipt: string;
  /** 挂到了已有工单下，没有新建 */
  linked: boolean;
}

interface Props {
  me: Staff;
  source: TicketSource;
  channel?: Channel | null;
  groupId?: string | null;
  groupName?: string | null;
  suggestionId?: string | null;
  messageIds?: string[];
  notify: (t: string) => void;
  onClose: () => void;
  onDone: (r: TicketDone) => void;
  /** 打开已有工单（查重提示里点编号） */
  onOpenTicket?: (id: string) => void;
}

// 企业微信单聊标出是和哪个号的单聊，免得和同名的群混在一起
const groupLabel = (g: Group) =>
  g.single
    ? `${g.single.contact_name}（单聊 · ${g.single.account_name}）`
    : g.group_name ?? `未命名的群 · ${g.group_id.slice(-4)}`;

export default function TicketDialog(props: Props) {
  const { me, source, notify, onClose, onDone } = props;
  const manual = source === "manual";
  const [phase, setPhase] = useState<"loading" | "form" | "ep">(manual ? "form" : "loading");
  const [draft, setDraft] = useState<TicketDraft>(EMPTY);
  const [aiError, setAiError] = useState<string | null>(null);
  const [options, setOptions] = useState<TicketOptions | null>(null);
  const [staff, setStaff] = useState<Staff[]>([]);
  const [assignee, setAssignee] = useState<string | null | undefined>(undefined); // undefined：按规则分
  const [busy, setBusy] = useState(false);
  const [created, setCreated] = useState<TicketDetail | null>(null);
  // 工单页新建：问题说明、选群、附截图和下面的字段在同一页，可以自己填，也可以让 AI 先整理
  const [text, setText] = useState("");
  const [groups, setGroups] = useState<Group[]>([]);
  const [groupKey, setGroupKey] = useState("");
  const [aiBusy, setAiBusy] = useState(false);
  const [aiDone, setAiDone] = useState(false);
  // 这个弹窗里自己加的附件：去掉就是不要了；从聊天带来的去掉后记成「没带上」，可以再带上（工单的聊天记录里照样看得到）
  const [mine, setMine] = useState<string[]>([]);
  const { uploading, upload } = useTicketUpload(notify, true);

  useEffect(() => {
    fetchTicketOptions().then(setOptions).catch(() => {});
    fetchStaff().then(setStaff).catch(() => {});
    if (manual) fetchGroups("all").then(setGroups).catch(() => {});
  }, [manual]);

  // 从会话进来：直接让 AI 整理这一轮（或这次会话）的聊天
  useEffect(() => {
    if (manual) return;
    const req = {
      channel: props.channel,
      group_id: props.groupId,
      suggestion_id: props.suggestionId ?? null,
      message_ids: props.messageIds ?? [],
    };
    prefillTicket({ ...req, source })
      .then((d) => setDraft({ ...EMPTY, ...d }))
      .catch((e: Error) => {
        // 模型出错也能手填：带上群和消息，正文用模板
        setAiError(e.message);
        setDraft({
          ...EMPTY,
          channel: req.channel ?? null,
          group_id: req.group_id ?? null,
          group_name: props.groupName ?? null,
          source_message_ids: req.message_ids,
        });
      })
      .finally(() => setPhase("form"));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const addFiles = (list: File[]) =>
    upload(list, (a) => {
      setMine((m) => [...m, a.id]);
      setDraft((d) =>
        d.attachments.some((x) => x.id === a.id)
          ? d
          : { ...d, attachments: [...d.attachments, a], hidden_attachments: (d.hidden_attachments ?? []).filter((x) => x.id !== a.id) },
      );
    });
  usePasteFiles(phase === "form", addFiles);
  const drop = useDropFiles(addFiles);

  const dirty = manual && (!!text.trim() || !!draft.title.trim() || draft.attachments.length > 0);
  const canClose = phase !== "ep" && !busy && !aiBusy && !dirty;
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && canClose && onClose();
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [canClose, onClose]);

  const pickGroup = (key: string) => {
    setGroupKey(key);
    const g = groups.find((x) => `${x.channel}:${x.group_id}` === key) ?? null;
    // 换了群，AI 按原来的群算的负责人不算数了，改回按规则分
    setDraft((d) => ({ ...d, channel: g?.channel ?? null, group_id: g?.group_id ?? null, group_name: g?.group_name ?? null, assignee: null, assignee_reason: "" }));
  };

  const aiFill = async () => {
    setAiBusy(true);
    setAiError(null);
    try {
      const d = await prefillTicket({
        channel: draft.channel,
        group_id: draft.group_id,
        text,
        attachment_ids: draft.attachments.filter((a) => mine.includes(a.id)).map((a) => a.id),
        source,
      });
      // 自己加的附件一个不丢；接口另外带回的（聊天里和这个问题有关的图）补在后面，之前去掉的还是不带
      const left = draft.hidden_attachments ?? [];
      const attachments = [
        ...draft.attachments,
        ...d.attachments.filter((a) => !draft.attachments.some((x) => x.id === a.id) && !left.some((x) => x.id === a.id)),
      ];
      const hidden = [...left, ...(d.hidden_attachments ?? []).filter((a) => !left.some((x) => x.id === a.id))].filter(
        (a) => !attachments.some((x) => x.id === a.id),
      );
      setDraft({ ...EMPTY, ...d, group_name: d.group_name ?? draft.group_name, attachments, hidden_attachments: hidden });
      setAiDone(true);
    } catch (e) {
      setAiError((e as Error).message);
    } finally {
      setAiBusy(false);
    }
  };

  const set = <K extends keyof TicketDraft>(k: K, v: TicketDraft[K]) => setDraft((d) => ({ ...d, [k]: v }));
  const missing = useMemo(() => {
    const m = missingSections(draft.body);
    if (!draft.customer.trim()) m.unshift("客户");
    if (!draft.customer_version.trim() && draft.customer.trim()) m.push("客户实际版本");
    return m;
  }, [draft.body, draft.customer, draft.customer_version]);
  const modules = (options?.modules[draft.product] ?? []).slice();
  if (draft.module && !modules.includes(draft.module)) modules.unshift(draft.module);

  const payload = (linkTo: string | null = null): CreateTicket => {
    // 自己写了问题说明但没让 AI 整理：原话附在正文后面，不丢
    const raw = manual && !aiDone ? text.trim() : "";
    return {
      title: draft.title.trim(),
      kind: draft.kind,
      priority: draft.priority,
      product: draft.product,
      module: draft.module,
      category: draft.category,
      customer: draft.customer.trim(),
      customer_version: draft.customer_version.trim(),
      // 下拉框里没有的值，界面上显示的是第一项「生产」：按看到的存（12-11 AI 把环境写成一长句，保存被拒）
      environment: (options?.environments ?? ["生产", "测试", "仿真", "验收"]).includes(draft.environment) ? draft.environment : "生产",
      body: raw && !draft.body.includes(raw) ? `${draft.body}\n\n原始描述：${raw}` : draft.body,
      source,
      channel: draft.channel ?? props.channel ?? null,
      group_id: draft.group_id ?? props.groupId ?? null,
      source_suggestion_id: props.suggestionId ?? null,
      source_message_ids: draft.source_message_ids,
      attachment_ids: draft.attachments.map((a) => a.id),
      hidden_attachment_ids: (draft.hidden_attachments ?? []).map((a) => a.id),
      // 弹窗里看到谁就是谁：没改过就用 AI 预填时按规则算出的负责人；都没有就不传，按规则分
      ...(assignee !== undefined ? { assignee_id: assignee } : draft.assignee ? { assignee_id: draft.assignee.id } : {}),
      link_to: linkTo,
    };
  };

  const save = async (toEp: boolean) => {
    if (!draft.title.trim()) return notify("先写个标题");
    if (uploading > 0) return notify("截图还在上传，等一下再保存");
    setBusy(true);
    try {
      const t = await createTicket(payload());
      notify(`已建工单 ${t.number}${t.assignee && t.assignee.id !== me.id ? `，负责人 ${t.assignee.name}` : ""}`);
      if (toEp) {
        setCreated(t);
        setPhase("ep");
      } else onDone({ ticket: t, receipt: draft.receipt, linked: false });
    } catch (e) {
      notify(`保存失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  const linkTo = async (id: string, number: string) => {
    setBusy(true);
    try {
      const t = await createTicket(payload(id));
      notify(`已挂到 ${number} 下，没有另建工单`);
      onDone({ ticket: t, receipt: draft.receipt, linked: true });
    } catch (e) {
      notify(`操作失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  if (phase === "ep" && created)
    return (
      <EpDialog
        ticket={created}
        onAccepted={setCreated}
        notify={notify}
        onClose={() => onDone({ ticket: created, receipt: draft.receipt, linked: false })}
        onFiled={(t) => onDone({ ticket: t, receipt: draft.receipt, linked: false })}
      />
    );

  const title = { conversation: "转工单", suggestion: "转工单", end: "问题没解决，转工单", manual: "新建工单" }[source];
  const autoLabel = !manual ? "按规则分（会话处理人，没人接就是你）" : draft.channel ? "按群负责人规则分" : "待分配（没选群）";
  const files = (
    <div className="tk-attach">
      <div className="tk-attach-label">截图和文件</div>
      <FileChips
        files={draft.attachments}
        uploading={uploading}
        onPick={addFiles}
        onRemove={(id) =>
          setDraft((d) => {
            const gone = d.attachments.find((a) => a.id === id);
            const left = d.hidden_attachments ?? [];
            return {
              ...d,
              attachments: d.attachments.filter((a) => a.id !== id),
              hidden_attachments: gone && !mine.includes(id) && !left.some((a) => a.id === id) ? [...left, gone] : left,
            };
          })
        }
        hint={PASTE_HINT}
      />
      {(draft.hidden_attachments?.length ?? 0) > 0 && (
        <div className="tk-attach-left muted">
          聊天里还有 {draft.hidden_attachments!.length} 个图或文件没带进工单（和这个问题关系不大或你去掉的，工单的聊天记录里照样看得到）
          <button
            type="button"
            className="link"
            onClick={() => setDraft((d) => ({ ...d, attachments: [...d.attachments, ...(d.hidden_attachments ?? [])], hidden_attachments: [] }))}
          >
            都带上
          </button>
        </div>
      )}
    </div>
  );

  return (
    <div className="dialog-mask" {...drop.handlers} onMouseDown={(e) => e.target === e.currentTarget && canClose && onClose()}>
      <div className={`dialog tk-dialog ${drop.over ? "tk-drop-over" : ""}`} role="dialog" aria-label={title}>
        <h3>
          {title}
          {phase === "form" && !aiError && (!manual || aiDone) && <small className="muted">AI 已预填，核对后保存</small>}
          <HelpVideoLink topic="ticket" />
        </h3>
        {drop.over && <div className="tk-drop-tip">松开就加到工单里</div>}

        {phase === "loading" && (
          <div className="tk-loading">
            <span className="spinner" />
            AI 正在从聊天里整理标题、正文，带出客户和版本…
          </div>
        )}

        {phase === "form" && (
          <>
            {manual && (
              <div className="tk-intake">
                <label>
                  问题说明
                  <textarea
                    rows={4}
                    autoFocus
                    value={text}
                    placeholder="电话、邮件、钉钉飞书群、同事转来的问题：贴一段原话或写几句。点「AI 整理」按提单规范填好下面的标题、正文和分类，截图里的报错也会一起看"
                    onChange={(e) => setText(e.target.value)}
                  />
                </label>
                <div className="tk-intake-row">
                  <label>
                    哪个群的客户（可不选）
                    <select value={groupKey} onChange={(e) => pickGroup(e.target.value)}>
                      <option value="">不关联群（负责人由管理员分配）</option>
                      {groups.map((g) => (
                        <option key={`${g.channel}:${g.group_id}`} value={`${g.channel}:${g.group_id}`}>{groupLabel(g)}</option>
                      ))}
                    </select>
                  </label>
                  <button
                    className="tk-btn primary tk-ai-btn"
                    disabled={aiBusy || uploading > 0 || (!text.trim() && draft.attachments.length === 0)}
                    onClick={aiFill}
                    title={aiDone ? "按问题说明和截图重新整理，会改掉下面已填的内容" : "按问题说明和截图填好下面的内容"}
                  >
                    {aiBusy ? "AI 整理中…" : aiDone ? "重新整理" : "AI 整理"}
                  </button>
                </div>
                {files}
                {aiBusy && (
                  <div className="tk-loading tk-loading-inline">
                    <span className="spinner" />
                    AI 正在整理，有截图的话会先识别里面的文字，可能要半分钟…
                  </div>
                )}
              </div>
            )}
            {aiError && <p className="tk-warn">AI 没整理成（{aiError}），可以自己填。</p>}
            {draft.duplicates.length > 0 && (
              <div className="tk-dup">
                <b>可能是同一个问题</b>
                {draft.duplicates.map((d) => (
                  <div key={d.id} className="tk-dup-row">
                    <button className="link" onClick={() => props.onOpenTicket?.(d.id)} title="打开这张工单">{d.number}</button>
                    <span className="tk-dup-title">{d.title}</span>
                    <StatusChip status={d.status} />
                    {d.reason && <span className="muted">{d.reason}</span>}
                    <button className="tk-btn" disabled={busy} onClick={() => linkTo(d.id, d.number)}>挂到它下面</button>
                  </div>
                ))}
                <p className="muted">挂上去以后不另建单，这个群会出现在那张工单的「关联的群」里，解决后一起回复。</p>
              </div>
            )}
            <div className={`tk-form ${aiBusy ? "tk-form-busy" : ""}`}>
              <label className="wide">
                标题
                <input value={draft.title} maxLength={256} placeholder="【客户】【产品/业务模块】具体场景与问题" onChange={(e) => set("title", e.target.value)} />
              </label>
              <label>
                类型
                <select
                  value={draft.kind}
                  onChange={(e) => {
                    const kind = e.target.value as TicketKind;
                    // 正文还是空模板时，跟着类型换模板（建议和工单的段不一样）
                    setDraft((d) => ({ ...d, kind, body: d.body === template(d.kind) ? template(kind) : d.body }));
                  }}
                >
                  {(options?.kinds ?? [
                    { value: "follow_up", label: "问题跟进" },
                    { value: "rd_support", label: "研发支持" },
                    { value: "suggestion", label: "产品建议" },
                  ]).map((k) => (
                    <option key={k.value} value={k.value}>{k.label}</option>
                  ))}
                </select>
              </label>
              <label>
                优先级
                <select value={draft.priority} onChange={(e) => set("priority", e.target.value as TicketDraft["priority"])} title={draft.priority_reason}>
                  {(options?.priorities ?? [
                    { value: "P0", label: "P0 紧急", desc: "" },
                    { value: "P1", label: "P1 高", desc: "" },
                    { value: "P2", label: "P2 一般", desc: "" },
                  ]).map((p) => (
                    <option key={p.value} value={p.value} title={limitTip(p)}>{p.label}</option>
                  ))}
                </select>
              </label>
              <label>
                产品
                <select value={draft.product} onChange={(e) => setDraft((d) => ({ ...d, product: e.target.value, module: "" }))}>
                  <option value="">待确认</option>
                  {(options?.products ?? ["有数BI", "知数", "指标平台", "数据中台"]).map((p) => (
                    <option key={p} value={p}>{p}</option>
                  ))}
                </select>
              </label>
              <label>
                业务模块
                {modules.length > 0 ? (
                  <select value={draft.module} onChange={(e) => set("module", e.target.value)}>
                    <option value="">待确认</option>
                    {modules.map((m) => (
                      <option key={m} value={m}>{m}</option>
                    ))}
                  </select>
                ) : (
                  <input value={draft.module} maxLength={64} placeholder={draft.product ? "如：离线开发" : "先选产品"} onChange={(e) => set("module", e.target.value)} />
                )}
              </label>
              <label>
                问题类别
                <select value={draft.category} onChange={(e) => set("category", e.target.value)}>
                  <option value="">待确认</option>
                  {(options?.categories ?? []).map((c) => (
                    <option key={c} value={c}>{c}</option>
                  ))}
                  {draft.category && !(options?.categories ?? []).includes(draft.category) && <option value={draft.category}>{draft.category}</option>}
                </select>
              </label>
              <label>
                环境
                <select value={draft.environment} onChange={(e) => set("environment", e.target.value)}>
                  {(options?.environments ?? ["生产", "测试"]).map((v) => (
                    <option key={v} value={v}>{v}</option>
                  ))}
                </select>
              </label>
              <label>
                <span>
                  客户{draft.customer_source === "档案卡" && <small className="muted">（档案卡带出）</small>}
                </span>
                <input value={draft.customer} maxLength={128} placeholder="客户名称" onChange={(e) => set("customer", e.target.value)} />
              </label>
              <label>
                客户实际版本
                <input value={draft.customer_version} maxLength={64} placeholder="如 LTS9.26" onChange={(e) => set("customer_version", e.target.value)} />
              </label>
              <label>
                负责人
                <select
                  value={assignee === undefined ? draft.assignee?.id ?? "__auto" : assignee ?? ""}
                  onChange={(e) => setAssignee(e.target.value === "__auto" ? undefined : e.target.value || null)}
                  title={draft.assignee_reason}
                >
                  {!draft.assignee && <option value="__auto">{autoLabel}</option>}
                  <option value="">待分配</option>
                  {draft.assignee && !staff.some((s) => s.id === draft.assignee!.id) && (
                    <option value={draft.assignee.id}>{draft.assignee.name}</option>
                  )}
                  {staff
                    .filter((s) => s.active && s.role !== "developer")
                    .map((s) => (
                      <option key={s.id} value={s.id}>
                        {s.name}
                        {s.id === me.id ? "（我）" : ""}
                        {s.id === draft.assignee?.id && draft.assignee_reason ? `（${draft.assignee_reason}）` : ""}
                      </option>
                    ))}
                </select>
              </label>
              <label className="wide">
                正文
                <textarea rows={8} value={draft.body} onChange={(e) => set("body", e.target.value)} />
              </label>
            </div>
            {!manual && files}
            {!manual && draft.group_name && (
              <p className="muted tk-src">
                来自「{draft.group_name}」
                {draft.source_message_ids.length > 0 && `，带上 ${draft.source_message_ids.length} 条聊天`}，详情页能跳回聊天原文。
              </p>
            )}
            {missing.length > 0 && (
              <p className="tk-warn">还要补：{missing.join("、")}。{draft.kind === "suggestion" ? "可先保存并查重，创建 EP 建议前再补齐。" : "可以先保存、问清楚客户再补；提到 EP 前必须补齐。"}</p>
            )}
            {!manual && draft.receipt && (
              <p className="muted tk-src">保存后，给客户的回执草稿会放进回复框：「{draft.receipt}」看过按发送就发出。</p>
            )}
            <div className="dialog-actions">
              <button disabled={busy} onClick={onClose}>取消</button>
              {draft.kind !== "follow_up" && (
                <button disabled={busy || aiBusy || !draft.title.trim()} onClick={() => save(true)}>{draft.kind === "suggestion" ? "保存并查重 EP" : "保存并提到 EP"}</button>
              )}
              <button className="primary" disabled={busy || aiBusy || !draft.title.trim()} onClick={() => save(false)}>保存工单</button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}

/** 列表里一行：编号、标题、客户、状态、时限 */
export function TicketLine({ t, onOpen }: { t: TicketBrief; onOpen: () => void }) {
  return (
    <button className="tk-line" onClick={onOpen} title="打开工单">
      <PriorityTag p={t.priority} />
      <span className="tk-line-no">{t.number}</span>
      <span className="tk-line-title">{t.title}</span>
      <StatusChip status={t.status} />
      <SlaChip sla={t.sla} />
    </button>
  );
}
