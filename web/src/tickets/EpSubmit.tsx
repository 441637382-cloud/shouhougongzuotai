// 一键提到 EP：模块、处理人、客户、版本从 EP 线上拿，确认后由工作台经发送电脑提单、回读核对、回填单号、泡泡通知处理人
import { useEffect, useMemo, useRef, useState } from "react";
import {
  fileEp,
  reconcileEp,
  searchEpCustomers,
  submitEp,
  type EpCandidate,
  type EpCustomer,
  type EpDuplicate,
  type EpForm,
  type TicketDetail,
} from "./api";
import { RdInput } from "./parts";

/** 预览只留段落、加粗、换行、图片这几样，其余标签和属性一律去掉 */
function safeHtml(html: string): string {
  const doc = new DOMParser().parseFromString(`<div>${html}</div>`, "text/html");
  const keep = new Set(["P", "STRONG", "B", "BR", "IMG", "UL", "OL", "LI", "SPAN"]);
  const walk = (node: Element) => {
    for (const el of Array.from(node.children)) {
      if (!keep.has(el.tagName)) {
        el.replaceWith(...Array.from(el.childNodes));
        continue;
      }
      for (const a of Array.from(el.attributes)) {
        const ok = el.tagName === "IMG" && (a.name === "alt" || (a.name === "src" && /^(\/api\/attachments\/|https:\/\/)/.test(a.value)));
        if (!ok) el.removeAttribute(a.name);
      }
      walk(el);
    }
  };
  const root = doc.body.firstElementChild!;
  walk(root);
  // 还没补的【待补充：…】标出来（只动文字，不碰标签）
  return root.innerHTML.replace(/【待补充[^】<]*】/g, (m) => `<mark class="tk-todo">${m}</mark>`);
}

const looksLikeAccount = (v: string) => /^[a-z0-9._-]+(@[a-z0-9.-]+\.[a-z]+)?$/i.test(v.trim());

type Phase = { kind: "form" } | { kind: "duplicates"; items: EpDuplicate[] } | { kind: "unknown"; candidates?: EpCandidate[] };

export function EpOneClick({
  ticket,
  form,
  bodyMissing,
  popoReady,
  contacts,
  notify,
  onFiled,
  onEdit,
  onManual,
}: {
  ticket: Pick<TicketDetail, "id" | "number" | "rd_contact">;
  form: EpForm;
  /** 工单本身还缺的内容（客户、版本、正文里的【待补充】），补齐前不能提 */
  bodyMissing: string[];
  popoReady: boolean;
  contacts: string[];
  notify: (t: string) => void;
  onFiled: (t: TicketDetail) => void;
  onEdit?: () => void;
  onManual: () => void;
}) {
  const [moduleId, setModuleId] = useState<number | null>(form.module_id);
  const defaultHandler = (id: number | null) => form.modules.find((m) => m.id === id)?.default_handler_email ?? null;
  const [handler, setHandler] = useState(form.handler_email ?? defaultHandler(form.module_id) ?? ticket.rd_contact ?? "");
  const handlerTouched = useRef(false);
  const [customer, setCustomer] = useState<EpCustomer | null>(form.customer.selected);
  const [query, setQuery] = useState(form.customer.query);
  const [choices, setChoices] = useState<EpCustomer[]>(form.customer.options);
  const [versionId, setVersionId] = useState<number | null>(form.version.selected_id);
  const [versionText, setVersionText] = useState(form.version.value);
  // 下拉选版本：EP 版本列表（select）或字段自带的选项（custom，数据中台的「发现问题版本」，泡泡 #58）
  const pickVersion = form.version.mode !== "text";
  const versionLabel = pickVersion ? form.version.label || "发现版本" : "客户实际版本";
  const extras = form.extras ?? [];
  const [extraIds, setExtraIds] = useState<Record<number, number | null>>(() =>
    Object.fromEntries(extras.map((x) => [x.id, x.selected_id])),
  );
  const [notifyRd, setNotifyRd] = useState(popoReady);
  const [busy, setBusy] = useState(false);
  const [seconds, setSeconds] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [phase, setPhase] = useState<Phase>(
    form.submit_state === "unknown" || form.submit_state === "submitting" ? { kind: "unknown" } : { kind: "form" },
  );
  const preview = useMemo(() => safeHtml(form.description_html), [form.description_html]);

  // 客户：EP 里的客户是下拉选项（上千个），按名字搜，选中一个
  useEffect(() => {
    if (customer || !query.trim()) return;
    const timer = window.setTimeout(() => {
      searchEpCustomers(ticket.id, query.trim())
        .then(setChoices)
        .catch(() => {});
    }, 300);
    return () => window.clearTimeout(timer);
  }, [query, customer, ticket.id]);

  useEffect(() => {
    if (!busy) return;
    setSeconds(0);
    const timer = window.setInterval(() => setSeconds((s) => s + 1), 1000);
    return () => window.clearInterval(timer);
  }, [busy]);

  const pickModule = (id: number | null) => {
    setModuleId(id);
    const d = defaultHandler(id);
    if (d && !handlerTouched.current) setHandler(d);
  };

  const lacks = [
    ...(moduleId ? [] : ["处理模块"]),
    ...(looksLikeAccount(handler) ? [] : ["处理人"]),
    ...(customer ? [] : ["EP 里的客户"]),
    ...(pickVersion ? (versionId ? [] : [versionLabel]) : versionText.trim() ? [] : ["客户实际版本"]),
    ...extras.filter((x) => !extraIds[x.id]).map((x) => x.name),
  ];
  const ready = !bodyMissing.length && !lacks.length && !busy;

  const done = (t: TicketDetail) => {
    const s = t.submit;
    const head = s?.state === "unverified"
      ? `已提到 EP：${t.ep_number}，但回读核对有出入，请打开 EP 看一眼`
      : `已提到 EP：${t.ep_number}，已核对${s ? `（${Math.round(s.elapsed_ms / 1000)} 秒）` : ""}`;
    const n = t.notify;
    const tail = !n ? "" : n.ok ? `，泡泡已通知 ${n.to}` : `；泡泡通知没发出去：${n.error}，可以在详情里再通知一次`;
    const warn = s?.warnings?.length ? `。${s.warnings.join("；")}` : "";
    notify(head + tail + warn);
    onFiled(t);
  };

  const submit = async (ignoreDuplicates = false) => {
    if (!moduleId || !customer) return;
    setBusy(true);
    setError(null);
    try {
      const r = await submitEp(ticket.id, {
        module_id: moduleId,
        handler_email: handler.trim(),
        customer_id: customer.id,
        customer_label: customer.label,
        version_id: pickVersion ? versionId : null,
        version_text: pickVersion ? null : versionText.trim(),
        extras: Object.fromEntries(Object.entries(extraIds).filter(([, v]) => v)) as Record<number, number>,
        notify: popoReady && notifyRd,
        ignore_duplicates: ignoreDuplicates,
      });
      if (r.kind === "duplicates") setPhase({ kind: "duplicates", items: r.items });
      else if (r.kind === "unknown") setPhase({ kind: "unknown" });
      else done(r.ticket);
    } catch (e) {
      setError((e as Error).message);
      setPhase({ kind: "form" });
    } finally {
      setBusy(false);
    }
  };

  const pickExisting = async (d: EpDuplicate) => {
    setBusy(true);
    try {
      const t = await fileEp(ticket.id, `Ticket-${d.id}`, popoReady && notifyRd ? handler.trim() : "");
      notify(`已记下 EP 上已有的 Ticket-${d.id}，没有新建`);
      onFiled(t);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const reconcile = async () => {
    setBusy(true);
    try {
      const t = await reconcileEp(ticket.id);
      if (t.ep_number) done(t);
      else if (t.ep_submit_state === "failed") {
        notify("EP 上没找到这张单，可以重新提交");
        setPhase({ kind: "form" });
      } else if (t.submit?.candidates?.length) {
        setPhase({ kind: "unknown", candidates: t.submit.candidates });
        notify("EP 上找到同名的单，但没法自动确认是这张，请看一眼");
      } else notify("EP 上还没核对到，过几分钟会自动再查");
    } catch (e) {
      notify(`核对失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  if (phase.kind === "unknown")
    return (
      <div className="tk-ep-unknown">
        <div className="tk-warn">
          EP 这次没有及时回话，不确定单子有没有建成。工作台会在几分钟内自动去 EP 按标题核对，找到对得上的会自动记下单号、通知处理人。
          <b>请不要再提交一次</b>，免得 EP 上出现两张。
        </div>
        {!!phase.candidates?.length && (
          <div className="tk-ep-dups">
            <div className="tk-warn">
              {phase.candidates.some((d) => d.mismatch.length)
                ? "EP 上有一张同名的单，但没法确认就是这张（原因写在单号后面），所以没有自动记下。打开看一眼，是这张再点「就是这张，记下它」："
                : "EP 上有不止一张同名的单，分不清是哪张，没有自动记下。打开看一眼，是哪张就记下哪张："}
            </div>
            <ul>
              {phase.candidates.map((d) => (
                <li key={d.id}>
                  <a href={d.url} target="_blank" rel="noreferrer">
                    Ticket-{d.id}
                  </a>
                  <span className="tk-ep-dup-name">{d.name}</span>
                  {d.state_name && <span className="muted">{d.state_name}</span>}
                  {!!d.mismatch.length && <span className="muted">{d.mismatch.join("；")}</span>}
                  <button className="link" disabled={busy} onClick={() => pickExisting(d)}>
                    就是这张，记下它
                  </button>
                </li>
              ))}
            </ul>
          </div>
        )}
        {error && <p className="error">{error}</p>}
        <div className="tk-ep-actions">
          <button className="primary" disabled={busy} onClick={reconcile}>
            {busy ? "核对中…" : "现在去 EP 核对一次"}
          </button>
        </div>
      </div>
    );

  if (phase.kind === "duplicates")
    return (
      <div className="tk-ep-dups">
        <div className="tk-warn">EP 上最近 90 天有标题相近的单子，先看一眼是不是同一个问题：</div>
        <ul>
          {phase.items.map((d) => (
            <li key={d.id}>
              <a href={d.url} target="_blank" rel="noreferrer">
                Ticket-{d.id}
              </a>
              <span className="tk-ep-dup-name">{d.name}</span>
              <span className="muted">{d.state_name}</span>
              <button className="link" disabled={busy} onClick={() => pickExisting(d)}>
                就是这张，记下它
              </button>
            </li>
          ))}
        </ul>
        {error && <p className="error">{error}</p>}
        <div className="tk-ep-actions">
          <button className="primary" disabled={busy} onClick={() => submit(true)}>
            {busy ? `正在提交…（${seconds} 秒）` : "都不是同一个问题，继续提交"}
          </button>
          <button disabled={busy} onClick={() => setPhase({ kind: "form" })}>
            返回
          </button>
        </div>
      </div>
    );

  return (
    <>
      <p className="tk-ep-target">
        一键提到 EP 的 <b>{form.target?.name}</b>（{form.target?.kind ?? "工单"}），报告人是你（{form.submitter_email}）。
        <button className="link" onClick={onManual}>
          改为手工提
        </button>
      </p>
      {bodyMissing.length > 0 && (
        <div className="tk-warn">
          工单还缺：{bodyMissing.join("、")}。按团队提单规范，补齐了才能提到 EP。
          {onEdit && (
            <button className="link" onClick={onEdit}>
              去补齐
            </button>
          )}
        </div>
      )}
      <div className="tk-ep-form">
        <label>
          <span>处理模块</span>
          <select value={moduleId ?? ""} onChange={(e) => pickModule(e.target.value ? Number(e.target.value) : null)}>
            <option value="">选 EP 里的处理模块</option>
            {form.modules.map((m) => (
              <option key={m.id} value={m.id}>
                {m.name}
                {m.default_handler_name ? `（默认 ${m.default_handler_name}）` : ""}
              </option>
            ))}
          </select>
        </label>
        <label>
          <span>处理人</span>
          <RdInput
            value={handler}
            onChange={(v) => {
              handlerTouched.current = true;
              setHandler(v);
            }}
            contacts={contacts}
          />
        </label>
        <div className="tk-ep-field">
          <span>EP 里的客户</span>
          {customer ? (
            <div className="tk-ep-picked">
              <span className="chip">{customer.label}</span>
              <button
                className="link"
                onClick={() => {
                  setCustomer(null);
                  setQuery(form.customer.query);
                }}
              >
                换一个
              </button>
            </div>
          ) : (
            <div className="tk-ep-search">
              <input value={query} placeholder="按客户名搜 EP 里的客户" onChange={(e) => setQuery(e.target.value)} />
              <div className="tk-ep-choices">
                {choices.length === 0 && <span className="muted">EP 里没搜到，换个叫法试试（比如简称、全称）</span>}
                {choices.slice(0, 8).map((c) => (
                  <button key={c.id} className="chip" onClick={() => setCustomer(c)}>
                    {c.label}
                  </button>
                ))}
              </div>
            </div>
          )}
        </div>
        <label>
          <span>{versionLabel}</span>
          {pickVersion ? (
            <select value={versionId ?? ""} onChange={(e) => setVersionId(e.target.value ? Number(e.target.value) : null)}>
              <option value="">选 EP 里的版本（工单里写的是 {form.version.value || "空"}）</option>
              {(form.version.options ?? []).map((v) => (
                <option key={v.id} value={v.id}>
                  {v.name}
                </option>
              ))}
            </select>
          ) : (
            <input value={versionText} onChange={(e) => setVersionText(e.target.value)} placeholder="如 V9.24" />
          )}
        </label>
        {extras.map((x) => (
          <label key={x.id}>
            <span>{x.name}</span>
            <select
              value={extraIds[x.id] ?? ""}
              onChange={(e) => setExtraIds((cur) => ({ ...cur, [x.id]: e.target.value ? Number(e.target.value) : null }))}
            >
              <option value="">选{x.name}（EP 里必填）</option>
              {x.options.map((o) => (
                <option key={o.id} value={o.id}>
                  {o.label}
                </option>
              ))}
            </select>
          </label>
        ))}
      </div>
      <div className="tk-ep-block">
        <div className="tk-ep-label">
          标题 · 优先级 {form.priority}
        </div>
        <div className="tk-ep-text selectable">{form.title}</div>
      </div>
      <div className="tk-ep-block">
        <div className="tk-ep-label">
          正文
          {form.images.length > 0 && <span className="muted">截图 {form.images.length} 张会直接嵌进正文</span>}
          {form.files.length > 0 && <span className="muted">其他文件 {form.files.length} 个作为附件</span>}
        </div>
        <div className="tk-ep-preview selectable" dangerouslySetInnerHTML={{ __html: preview }} />
      </div>
      {error && <p className="error">没提成：{error}</p>}
      <div className="tk-ep-submit">
        {popoReady && (
          <label className="tk-check">
            <input type="checkbox" checked={notifyRd} onChange={(e) => setNotifyRd(e.target.checked)} />
            提完用泡泡通知处理人
          </label>
        )}
        {!bodyMissing.length && lacks.length > 0 && <span className="muted">还要选：{lacks.join("、")}</span>}
        <button className="primary" disabled={!ready} onClick={() => submit(false)}>
          {busy ? `正在提到 EP…（${seconds} 秒）` : "一键提到 EP"}
        </button>
      </div>
      {busy && <p className="muted tk-hint">正在查重、上传截图、建单、回读核对，一般半分钟内完成。请不要关掉这个窗口。</p>}
    </>
  );
}
