// 工单页、会话页共用的小部件：状态、时限、带「待补充」标记的正文、EP 规范稿、选同事
import { Fragment, useEffect, useMemo, useRef, useState, type RefObject } from "react";
import { fetchStaff, type Staff } from "../api";
import CopyButton, { copyText } from "../CopyButton";
import { EpOneClick } from "./EpSubmit";
import { EpReview, type EpReviewResult } from "./EpReview";
import {
  fetchEpDraft,
  fetchEpForm,
  fetchTicketOptions,
  fileEp,
  STATUS_LABEL,
  TODO_RE,
  type EpDraft,
  type EpForm,
  type EpSections,
  type Sla,
  type TicketDetail,
  type TicketOptions,
  type TicketStatus,
} from "./api";

export function StatusChip({ status, epStatus }: { status: TicketStatus; epStatus?: string | null }) {
  return (
    <span className={`tk-status ${status}`}>
      {STATUS_LABEL[status]}
      {status === "wait_rd" && epStatus ? ` · EP ${epStatus}` : ""}
    </span>
  );
}

const SLA_TIP: Record<Sla["kind"], string> = { first_response: "接单时限", resolve: "给客户答复的时限" };

/** 优先级下拉的提示：什么情况选它、多久响应和解决 */
export const limitTip = (p: { desc: string; first_response?: string; resolve?: string }) =>
  [p.desc, p.first_response && p.resolve ? `${p.first_response}响应，${p.resolve}解决` : ""].filter(Boolean).join("\n");

export function SlaChip({ sla }: { sla: Sla }) {
  if (!sla.label || sla.state === "done") return null; // 已解决 / 已关闭，状态标签已经说明了
  const due = sla.due_at ? `，截止 ${fmtTime(sla.due_at)}` : "";
  return (
    <span className={`tk-sla ${sla.state}`} title={sla.state === "paused" ? "等客户、等研发时不算技术支持的时间" : `${SLA_TIP[sla.kind]}${due}`}>
      {sla.label}
    </span>
  );
}

export function PriorityTag({ p }: { p: string }) {
  return <span className={`tk-pri ${p}`}>{p}</span>;
}

export function fmtTime(iso: string) {
  const d = new Date(iso);
  const hm = d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  if (new Date().toDateString() === d.toDateString()) return `今天 ${hm}`;
  return `${d.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" })} ${hm}`;
}

/** 正文按原样换行显示，「【待补充：…】」标成橙色 */
export function BodyText({ text }: { text: string }) {
  const parts = useMemo(() => {
    const out: { t: string; todo: boolean }[] = [];
    let last = 0;
    for (const m of text.matchAll(TODO_RE)) {
      if (m.index! > last) out.push({ t: text.slice(last, m.index), todo: false });
      out.push({ t: m[0], todo: true });
      last = m.index! + m[0].length;
    }
    if (last < text.length) out.push({ t: text.slice(last), todo: false });
    return out;
  }, [text]);
  return (
    <div className="tk-body selectable">
      {parts.map((p, i) => (p.todo ? <mark key={i} className="tk-todo">{p.t}</mark> : <Fragment key={i}>{p.t}</Fragment>))}
    </div>
  );
}

/** 正文里还带「待补充」的段名（和后端同一个算法：段名是行首「xx：」） */
export function missingSections(body: string): string[] {
  const out: string[] = [];
  let section = "";
  for (const line of body.split("\n")) {
    const m = line.match(/^\s*([^：:\s]{1,8})[：:]/);
    if (m) section = m[1];
    if (/【待补充/.test(line) && section && !out.includes(section)) out.push(section);
  }
  return out;
}

/**
 * 选一位同事：在线的、手上活少的排前面。
 * 点面板外面、按 Esc 都会关；anchor 是打开它的按钮，点那个按钮交给按钮自己切换开关。
 */
export function StaffPicker({
  exclude = [],
  hint,
  anchor,
  onPick,
  onClose,
}: {
  exclude?: string[];
  hint?: string;
  anchor?: RefObject<HTMLElement>;
  onPick: (s: Staff) => void;
  onClose: () => void;
}) {
  const [staff, setStaff] = useState<Staff[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [q, setQ] = useState("");
  const box = useRef<HTMLDivElement>(null);
  const close = useRef(onClose);
  close.current = onClose;
  useEffect(() => {
    fetchStaff()
      .then(setStaff)
      .catch((e: Error) => setError(e.message));
  }, []);
  useEffect(() => {
    const onDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (box.current?.contains(target) || anchor?.current?.contains(target)) return;
      close.current();
    };
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && close.current();
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [anchor]);
  const list = (staff ?? [])
    .filter((s) => s.active && s.role !== "developer" && !exclude.includes(s.id) && (!q.trim() || s.name.includes(q.trim())))
    .sort((a, b) => Number(b.online) - Number(a.online) || a.open_count - b.open_count);
  return (
    <div ref={box} className="transfer-pop tk-picker" role="dialog">
      {hint && <p className="hint">{hint}</p>}
      <input className="tk-picker-q" autoFocus placeholder="搜同事" value={q} onChange={(e) => setQ(e.target.value)} />
      {error && <p className="hint err">加载同事失败：{error}</p>}
      {!staff && !error && <p className="hint">加载中…</p>}
      <ul className="people">
        {list.map((s) => (
          <li key={s.id}>
            <button onClick={() => onPick(s)}>
              <span className="ava s">
                {s.name.slice(0, 1)}
                <i className={`st-dot ${s.online ? "online" : s.status === "away" ? "away" : "off"}`} />
              </span>
              <span className="nm">{s.name}</span>
              {s.team && <span className="team-tag">{s.team.name}</span>}
              <span className="meta">{s.online ? "在线" : s.status === "away" ? "离开" : "不在线"}</span>
            </button>
          </li>
        ))}
      </ul>
    </div>
  );
}

interface EpDialogProps {
  ticket: TicketDetail;
  notify: (t: string) => void;
  onClose: () => void;
  onEdit?: () => void;
  onAccepted: (t: TicketDetail) => void;
  onFiled: (t: TicketDetail) => void;
}

export function EpDialog(props: EpDialogProps) {
  const { ticket } = props;
  if (ticket.kind !== "suggestion") return <EpComposer {...props} />;
  return (
    <EpReview
      key={`${ticket.id}:${ticket.status}:${ticket.updated_at}`}
      {...props}
      renderForm={(review) => <EpComposer {...props} review={review} />}
    />
  );
}

function EpComposer({ ticket, notify, onClose, onEdit, onFiled, review }: EpDialogProps & { review?: EpReviewResult }) {
  const [draft, setDraft] = useState<EpDraft | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [number, setNumber] = useState(ticket.ep_number ?? "");
  const [rd, setRd] = useState(ticket.rd_contact ?? "");
  const [options, setOptions] = useState<TicketOptions | null>(null);
  const [busy, setBusy] = useState(false);
  // 一键提 EP 的表单；拿不到（老后端、EP 不通）就只走手工
  const [form, setForm] = useState<EpForm | null>(null);
  const [formFailed, setFormFailed] = useState<string | null>(null);
  const [manual, setManual] = useState(false);
  // 数据中台可以改提到别的子产品（12-17 定），换了就重新从 EP 取一遍
  const [subProduct, setSubProduct] = useState<number | null>(null);
  const [keep, setKeep] = useState<{ sections: EpSections; reporter: string } | null>(null);

  useEffect(() => {
    fetchEpDraft(ticket.id)
      .then(setDraft)
      .catch((e: Error) => setError(e.message));
    fetchTicketOptions().then(setOptions).catch(() => {});
  }, [ticket.id]);

  useEffect(() => {
    let current = true;
    setForm(null);
    setFormFailed(null);
    fetchEpForm(ticket.id, subProduct)
      .then((result) => {
        if (!current) return;
        if (review && (result.ep_number || ["submitting", "unknown", "unverified"].includes(result.submit_state ?? ""))) {
          review.recheck("EP 状态已变更，请刷新工单后核对。", true);
          return;
        }
        if (review && result.supported && (!result.advise || !result.revision)) throw new Error("未取得最新建议表单");
        setForm(result);
      })
      .catch((e: Error) => current && setFormFailed(e.message));
    return () => { current = false; };
  }, [ticket.id, ticket.kind, subProduct]);

  const oneClick = !manual && !!form?.supported && !ticket.ep_number;
  const waitingForm = !manual && !form && !formFailed && !ticket.ep_number;
  const whyManual = form && !form.supported ? form.reason : formFailed ? `一键提交暂时用不了（${formFailed}）` : null;

  const copyAll = async () => {
    if (!draft) return;
    const ok = await copyText(`${draft.title}\n\n${draft.body}`);
    notify(ok ? "标题和正文已复制，到 EP 里粘贴" : "复制失败，请手动选中复制");
  };

  const canSave = !busy && (review ? /^Advise-[1-9]\d{0,14}$/.test(number.trim()) : !!number.trim());
  const save = async () => {
    if (!canSave) return;
    setBusy(true);
    try {
      const t = await fileEp(ticket.id, number.trim(), review ? "" : rd.trim());
      const n = t.notify;
      notify(
        review ? "已记下历史 EP 建议" : !n
          ? `已记下 EP 单号 ${t.ep_number}，工单转为「等研发」`
          : n.ok
            ? `已记下 EP 单号 ${t.ep_number}，泡泡已通知研发 ${n.to}`
            : `已记下 EP 单号 ${t.ep_number}，但泡泡通知没发出去：${n.error}。可以在工单详情里再通知一次`,
      );
      onFiled(t);
    } catch (e) {
      notify(`保存失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  const missingSuggestion = review && !manual && form?.reason?.startsWith("请先补齐");
  const kindWord = ticket.kind === "suggestion" ? "建议" : "工单";
  return (
    <div className="dialog-mask" onMouseDown={(e) => !busy && e.target === e.currentTarget && onClose()}>
      <div className={`dialog tk-dialog tk-ep${review ? " tk-review" : ""}`} role="dialog" aria-label="提到 EP">
        <h3>{review ? "提交 EP 产品建议" : `提到 EP · ${ticket.number}`}</h3>
        {review && (
          <p>{review.dismissed.length ? `已排除 ${review.dismissed.length} 条相似记录。` : "本次未找到匹配的需求或建议。"}
            <button className="link" disabled={busy} onClick={() => review.recheck()}>重新查重</button>
          </p>
        )}
        {error && <p className="error">生成规范稿失败：{error}</p>}
        {(waitingForm || (!draft && !error)) && <p className="muted">正在按团队提单规范生成，并从 EP 取模块和客户…</p>}
        {draft && oneClick && form && (
          <EpOneClick
            key={form.target?.sub_product_id ?? 0}
            ticket={ticket}
            form={form}
            review={review}
            onBusy={setBusy}
            bodyMissing={form.template ? [] : draft.missing}
            onSubProduct={(id, k) => {
              setKeep(k);
              setSubProduct(id);
            }}
            keep={keep}
            popoReady={!review && !!options?.popo_ready}
            contacts={options?.rd_contacts ?? []}
            notify={notify}
            onFiled={onFiled}
            onEdit={onEdit}
            onManual={() => setManual(true)}
          />
        )}
        {missingSuggestion && (
          <div className="tk-warn">
            {form?.reason}，再创建 EP 建议。
            {onEdit ? <button className="link" onClick={onEdit}>去补齐</button> : "请关闭窗口后在工单详情里修改。"}
          </div>
        )}
        {draft && !oneClick && !waitingForm && !missingSuggestion && (
          <>
            {whyManual && !ticket.ep_number && <p className="muted tk-hint">{whyManual}，下面复制规范稿到 EP 手工提。</p>}
            {manual && form?.supported && (
              <p className="muted tk-hint">
                <button className="link" disabled={busy} onClick={() => setManual(false)}>改回一键提交</button>
              </p>
            )}
            <p className="tk-ep-target">
              {draft.target ? (
                <>
                  提到 EP 的 <b>{draft.target.name}</b>（{draft.target.kind}）
                </>
              ) : (
                <>数据中台的{kindWord}进 EP 哪个子产品还没定，先复制规范稿，问一下该提到哪里</>
              )}
            </p>
            {!draft.ready && (
              <div className="tk-warn">
                还缺：{draft.missing.join("、") || "必填项"}。按团队提单规范，补齐了才能提到 EP。
                {onEdit && (
                  <button className="link" onClick={onEdit}>去补齐</button>
                )}
              </div>
            )}
            <div className="tk-ep-block">
              <div className="tk-ep-label">
                标题 {draft.ready && <CopyButton text={draft.title} label="复制" title="复制标题" />}
              </div>
              <div className="tk-ep-text selectable">{draft.title}</div>
            </div>
            <div className="tk-ep-block">
              <div className="tk-ep-label">
                正文 {draft.ready && <CopyButton text={draft.body} label="复制" title="复制正文" />}
              </div>
              <BodyText text={draft.body} />
            </div>
            <div className="tk-ep-block">
              <div className="tk-ep-label">分类信息（在 EP 的表单里选）</div>
              <dl className="tk-ep-class">
                {draft.classification.map((c) => (
                  <Fragment key={c.label}>
                    <dt>{c.label}</dt>
                    <dd className={c.value === "待确认" || !c.value ? "muted" : ""}>{c.value || "待确认"}</dd>
                  </Fragment>
                ))}
              </dl>
            </div>
            <div className="tk-ep-actions">
              <button className={review ? "" : "primary"} disabled={!draft.ready || busy} onClick={copyAll}>复制标题和正文</button>
              {draft.target && (
                <a className={`tk-btn ${draft.ready ? "" : "disabled"}`} href={draft.ready ? draft.target.url : undefined} target="_blank" rel="noreferrer">
                  打开 EP ↗
                </a>
              )}
            </div>
            <div className="tk-ep-fill">
              <label>
                {review ? "仅回填历史 Advise 建议号。新建议请重新查重后关联。" : "在 EP 提完后，把单号贴回来"}
                <input value={number} disabled={busy} placeholder={review ? "Advise-数字" : "如 Ticket-44957"} onChange={(e) => setNumber(e.target.value)} onKeyDown={(e) => e.key === "Enter" && save()} />
              </label>
              {!review && options?.popo_ready && (
                <label>
                  研发接口人（选填）
                  <RdInput value={rd} onChange={setRd} contacts={options.rd_contacts ?? []} onEnter={save} />
                </label>
              )}
              <button className="primary" disabled={!canSave} onClick={save}>
                {busy ? "保存中…" : !review && options?.popo_ready && rd.trim() ? "记下单号并通知研发" : "记下单号"}
              </button>
            </div>
            {!review && options?.popo_ready && (
              <p className="muted tk-hint">填了研发接口人，记下单号后「智能客服运营」机器人会在泡泡里给他发一张工单卡片：标题、客户和版本、现象、诉求和 EP 链接。</p>
            )}
          </>
        )}
        <div className="dialog-actions">
          <button disabled={busy} onClick={onClose}>关闭</button>
        </div>
      </div>
    </div>
  );
}

/** 研发的泡泡账号：写邮箱前缀就行，最近通知过的人可以直接选 */
export function RdInput({
  value,
  onChange,
  contacts,
  onEnter,
  autoFocus,
}: {
  value: string;
  onChange: (v: string) => void;
  contacts: string[];
  onEnter?: () => void;
  autoFocus?: boolean;
}) {
  const id = useMemo(() => `rd-contacts-${Math.random().toString(36).slice(2, 8)}`, []);
  return (
    <>
      <input
        value={value}
        list={id}
        autoFocus={autoFocus}
        placeholder="泡泡账号，如 zhangsan 或 zhangsan@corp.netease.com"
        onChange={(e) => onChange(e.target.value)}
        onKeyDown={(e) => e.key === "Enter" && onEnter?.()}
      />
      <datalist id={id}>
        {contacts.map((c) => (
          <option key={c} value={c} />
        ))}
      </datalist>
    </>
  );
}
