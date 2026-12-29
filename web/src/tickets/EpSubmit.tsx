// 一键提到 EP：模块、处理人、客户、版本从 EP 线上拿，确认后由工作台经发送电脑提单、回读核对、回填单号、泡泡通知处理人
import { useEffect, useMemo, useRef, useState } from "react";
import {
  EP_SECTION_LABELS,
  fileEp,
  reconcileEp,
  searchEpCustomers,
  submitEp,
  type EpCandidate,
  type EpCustomer,
  type EpDuplicate,
  type EpForm,
  type EpSections,
  type TicketDetail,
} from "./api";
import { RdInput } from "./parts";
import type { EpReviewResult } from "./EpReview";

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

/** 样板三段里空着或还写着【待补充】的段 */
const sectionGaps = (s: EpSections) =>
  EP_SECTION_LABELS.filter(([k]) => !s[k].trim() || s[k].includes("待补充")).map(([, label]) => label.split("、")[1]);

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
  onSubProduct,
  keep,
  review,
  onBusy,
}: {
  review?: EpReviewResult;
  onBusy: (busy: boolean) => void;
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
  /** 按样板提的产品换子产品：重新从 EP 取模块、客户、版本；已经写好的描述和报告人带过去 */
  onSubProduct?: (id: number, keep: { sections: EpSections; reporter: string }) => void;
  keep?: { sections: EpSections; reporter: string } | null;
}) {
  // 按样板提（数据中台，12-17 易永洁和王松定）：负责人留空要自己选、模块要点确认、报告人可改、描述分三段
  const template = !!form.template;
  const [projectId, setProjectId] = useState<number | null>(null);
  const submitting = useRef(false);
  const sp = form.target?.sub_product_id ?? null;
  const [moduleId, setModuleId] = useState<number | null>(form.module_id);
  const [moduleConfirmed, setModuleConfirmed] = useState(!form.module_confirm);
  const defaultHandler = (id: number | null) => form.modules.find((m) => m.id === id)?.default_handler_email ?? null;
  const [handler, setHandler] = useState(
    template ? (form.handler_email ?? "") : (form.handler_email ?? defaultHandler(form.module_id) ?? ticket.rd_contact ?? ""),
  );
  const handlerWord = template || review ? "负责人" : "处理人";
  const [reporter, setReporter] = useState(keep?.reporter ?? form.submitter_email ?? "");
  const [sections, setSections] = useState<EpSections>(keep?.sections ?? form.sections ?? { version: "", summary: "", detail: "" });
  const handlerTouched = useRef(false);
  const [customer, setCustomer] = useState<EpCustomer | null>(form.customer.selected);
  const [query, setQuery] = useState(form.customer.query);
  const [searchStatus, setSearchStatus] = useState("");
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
    let active = true;
    setSearchStatus("正在搜索客户…");
    const timer = window.setTimeout(() => {
      searchEpCustomers(ticket.id, query.trim(), template ? sp : null)
        .then((items) => {
          if (!active) return;
          setChoices(items);
          setSearchStatus("");
        })
        .catch(() => active && setSearchStatus("客户搜索失败，请重新输入。"));
    }, 300);
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [query, customer, ticket.id, template, sp]);

  useEffect(() => {
    if (!busy) return;
    setSeconds(0);
    const timer = window.setInterval(() => setSeconds((s) => s + 1), 1000);
    return () => window.clearInterval(timer);
  }, [busy]);

  const pickModule = (id: number | null) => {
    setModuleId(id);
    setModuleConfirmed(true); // 自己选的就算确认过
    const d = defaultHandler(id);
    if (!handlerTouched.current && !template && (d || review)) setHandler(d ?? "");
  };

  const gaps = template ? sectionGaps(sections) : [];
  const lacks = [
    ...(review && !projectId ? ["项目"] : []),
    ...(moduleId ? [] : ["处理模块"]),
    ...(moduleId && !moduleConfirmed ? ["确认处理模块"] : []),
    ...(looksLikeAccount(handler) ? [] : [handlerWord]),
    ...(template && !looksLikeAccount(reporter) ? ["报告人"] : []),
    ...(customer ? [] : ["EP 里的客户"]),
    ...(pickVersion ? (versionId ? [] : [versionLabel]) : versionText.trim() ? [] : ["客户实际版本"]),
    ...extras.filter((x) => !extraIds[x.id]).map((x) => x.name),
    ...gaps.map((g) => `描述「${g}」`),
  ];
  const ready = !bodyMissing.length && !lacks.length && !busy;

  const done = (t: TicketDetail) => {
    const s = t.submit;
    if (review) {
      const warnings = s?.warnings?.join("、");
      notify(s?.state === "created" ? "已提交 EP 建议并核对" : `已记录 EP 建议，请打开 EP 核对${warnings || "提交结果"}`);
      onFiled(t);
      return;
    }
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
    if (submitting.current || !ready || !moduleId || !customer || (review && !projectId)) return;
    submitting.current = true;
    onBusy(true);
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
        ignore_duplicates: !review && ignoreDuplicates,
        ...(review && projectId ? { project_id: projectId, revision: form.revision, dismissed_matches: review.dismissed, module_confirmed: moduleConfirmed } : {}),
        ...(template
          ? { sub_product_id: sp, sections, submit_email: reporter.trim(), module_confirmed: moduleConfirmed }
          : {}),
      });
      if (review && r.kind === "duplicates") review.recheck("提交前发现匹配记录，请重新核对。");
      else if (review && r.kind === "unknown") review.recheck("", true);
      else if (r.kind === "duplicates") setPhase({ kind: "duplicates", items: r.items });
      else if (r.kind === "unknown") setPhase({ kind: "unknown" });
      else done(r.ticket);
    } catch (e) {
      setError((e as Error).message);
      setPhase({ kind: "form" });
    } finally {
      submitting.current = false;
      setBusy(false);
      onBusy(false);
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
      {review ? (
        <p className="tk-ep-target">
          提交到 <b>{form.target?.name}</b> · 报告人 {form.submitter_email}
          <button className="link" disabled={busy} onClick={onManual}>改为手工提</button>
        </p>
      ) : template ? (
        <p className="tk-ep-target">
          按数据中台的提单样板一键提到 EP。
          <button className="link" disabled={busy} onClick={onManual}>
            改为手工提
          </button>
        </p>
      ) : (
        <p className="tk-ep-target">
          一键提到 EP 的 <b>{form.target?.name}</b>（{form.target?.kind ?? "工单"}），报告人是你（{form.submitter_email}）。
          <button className="link" disabled={busy} onClick={onManual}>
            改为手工提
          </button>
        </p>
      )}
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
      <fieldset disabled={busy} className="tk-ep-form">
        {review && (
          <label>
            <span>项目</span>
            <select value={projectId ?? ""} required onChange={(e) => setProjectId(Number(e.target.value) || null)}>
              <option value="">请选择 EP 项目</option>
              {form.projects?.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
            </select>
          </label>
        )}
        {template && !!form.target?.options?.length && (
          <label>
            <span>子产品</span>
            <select value={sp ?? ""} disabled={busy} onChange={(e) => onSubProduct?.(Number(e.target.value), { sections, reporter })}>
              {form.target.options.map((o) => (
                <option key={o.id} value={o.id}>
                  {o.name}
                </option>
              ))}
            </select>
          </label>
        )}
        <div className="tk-ep-field">
          <span>处理模块</span>
          <div className="tk-ep-module">
            <select aria-label="处理模块" value={moduleId ?? ""} onChange={(e) => pickModule(e.target.value ? Number(e.target.value) : null)}>
              <option value="">选 EP 里的处理模块</option>
              {form.modules.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.name}
                  {m.default_handler_name ? `（默认 ${m.default_handler_name}）` : ""}
                </option>
              ))}
            </select>
            {moduleId && !moduleConfirmed && (
              <button type="button" className="primary small" onClick={() => setModuleConfirmed(true)}>
                确认
              </button>
            )}
            {moduleId && moduleConfirmed && template && <span className="muted">已确认</span>}
          </div>
          {moduleId && !moduleConfirmed && (
            <span className="tk-warn-inline">
              {form.module_guessed ? "这是 AI 按工单内容猜的，" : ""}看一下模块对不对，对就点「确认」，不对直接换
            </span>
          )}
        </div>
        <label>
          <span>{handlerWord}</span>
          <RdInput
            value={handler}
            onChange={(v) => {
              handlerTouched.current = true;
              setHandler(v);
            }}
            contacts={contacts}
          />
        </label>
        {template && (
          <label>
            <span>报告人</span>
            <input
              value={reporter}
              onChange={(e) => setReporter(e.target.value)}
              placeholder="公司邮箱或邮箱前缀，默认是你"
            />
          </label>
        )}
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
              <input aria-label="EP 里的客户" value={query} placeholder="按客户名搜 EP 里的客户" onChange={(e) => {
                setChoices([]);
                setSearchStatus("");
                setQuery(e.target.value);
              }} />
              <div className="tk-ep-choices">
                {searchStatus ? <span className="muted" role="status">{searchStatus}</span> :
                  !choices.length && <span className="muted">{query.trim() ? "EP 里没搜到，试试简称或全称" : "请输入客户名"}</span>}
                {!searchStatus && choices.slice(0, 8).map((c) => (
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
            <input readOnly={!!review} value={versionText} onChange={(e) => setVersionText(e.target.value)} placeholder={review ? "请在工作台补齐版本" : "如 V9.24"} />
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
      </fieldset>
      <div className="tk-ep-block">
        <div className="tk-ep-label">
          标题 · 优先级 {form.priority}
        </div>
        <div className="tk-ep-text selectable">{form.title}</div>
      </div>
      {template ? (
        <div className="tk-ep-block">
          <div className="tk-ep-label">
            描述（按样板三段，工单里能带的已带上，空着的要补上才能提）
            {form.files.length > 0 && <span className="muted">其他文件 {form.files.length} 个作为附件</span>}
          </div>
          {EP_SECTION_LABELS.map(([key, label]) => {
            const gap = gaps.includes(label.split("、")[1]);
            return (
              <label key={key} className={`tk-ep-section${gap ? " gap" : ""}`}>
                <span>
                  {label}
                  {gap && <em>必填</em>}
                </span>
                <textarea
                  rows={key === "detail" ? 6 : 2}
                  value={sections[key]}
                  placeholder={
                    key === "version"
                      ? "客户的产品版本、环境，如 EasyData-V8.0 生产环境"
                      : key === "summary"
                        ? "一句话说清是什么问题"
                        : "怎么出现的、实际现象、报错信息、已经试过什么"
                  }
                  onChange={(e) => setSections((cur) => ({ ...cur, [key]: e.target.value }))}
                />
                {key === "detail" && form.images.length > 0 && (
                  <span className="muted">截图 {form.images.length} 张会放在问题详情后面</span>
                )}
              </label>
            );
          })}
        </div>
      ) : (
        <div className="tk-ep-block">
          <div className="tk-ep-label">
            正文
            {form.images.length > 0 && <span className="muted">截图 {form.images.length} 张会直接嵌进正文</span>}
            {form.files.length > 0 && <span className="muted">其他文件 {form.files.length} 个作为附件</span>}
          </div>
          <div className="tk-ep-preview selectable" dangerouslySetInnerHTML={{ __html: preview }} />
        </div>
      )}
      {error && <p className="error" role="alert">{review ? "提交未确认。" : "没提成："}{error}</p>}
      <div className="tk-ep-submit">
        {popoReady && (
          <label className="tk-check">
            <input type="checkbox" checked={notifyRd} onChange={(e) => setNotifyRd(e.target.checked)} />
            提完用泡泡通知{handlerWord}
          </label>
        )}
        {!bodyMissing.length && lacks.length > 0 && <span className="muted">还差：{lacks.join("、")}</span>}
        <button className="primary" disabled={!ready} onClick={() => submit(false)}>
          {busy ? `正在提到 EP…（${seconds} 秒）` : review ? "一键提交 EP 建议" : "一键提到 EP"}
        </button>
      </div>
      {busy && <p className="muted tk-hint">正在查重、上传截图、建单、回读核对，一般半分钟内完成。请不要关掉这个窗口。</p>}
    </>
  );
}
