// 维保到期跟进：左边按分类列出要跟的客户，右边改分类、下次跟进，记和销售沟通的进展
import { useCallback, useEffect, useMemo, useState } from "react";
import {
  CLOSED_STAGES,
  addNote,
  createRenewal,
  daysFrom,
  deleteRenewal,
  fetchNotes,
  fetchRenewals,
  updateRenewal,
  type RenewalFields,
  type RenewalItem,
  type RenewalList,
  type RenewalNote,
} from "./api";
import "./renewal.css";

const OPEN = "要跟进";
const ALL = "全部";
const NEW = -1; // 右边是「新增客户」表单

const EMPTY: RenewalFields = {
  customer: "",
  product: "BI",
  expire_on: null,
  expire_basis: "",
  fpm: "",
  sales: "",
  support: "",
  stage: "找销售推进",
  situation: "",
  next_step: "",
  next_on: null,
};

const fieldsOf = (it: RenewalItem): RenewalFields => ({
  customer: it.customer,
  product: it.product,
  expire_on: it.expire_on,
  expire_basis: it.expire_basis,
  fpm: it.fpm,
  sales: it.sales,
  support: it.support,
  stage: it.stage,
  situation: it.situation,
  next_step: it.next_step,
  next_on: it.next_on,
});

const fmtTime = (iso: string) => {
  const d = new Date(iso);
  const p = (n: number) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
};

function Expire({ today, date }: { today: string; date: string | null }) {
  if (!date) return <span className="rn-exp none">到期未知</span>;
  const n = daysFrom(today, date);
  if (n < 0) return <span className="rn-exp over">已过期 {-n} 天</span>;
  if (n <= 30) return <span className="rn-exp soon">{n === 0 ? "今天到期" : `${n} 天后到期`}</span>;
  return <span className="rn-exp">{date} 到期</span>;
}

function NextOn({ today, date }: { today: string; date: string | null }) {
  if (!date) return null;
  const n = daysFrom(today, date);
  return <span className={`rn-next ${n <= 0 ? "due" : ""}`}>{n <= 0 ? "该跟进了" : `${date.slice(5)} 再跟`}</span>;
}

export default function RenewalPage() {
  const [data, setData] = useState<RenewalList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [filter, setFilter] = useState(OPEN);
  const [q, setQ] = useState("");
  const [selected, setSelected] = useState<number | null>(null);

  const load = useCallback(
    () =>
      fetchRenewals()
        .then((d) => {
          setData(d);
          setError(null);
        })
        .catch((e: Error) => setError(e.message)),
    [],
  );
  useEffect(() => {
    load();
  }, [load]);

  const items = data?.items ?? [];
  const counts = useMemo(() => {
    const c: Record<string, number> = { [ALL]: items.length, [OPEN]: 0 };
    for (const it of items) {
      c[it.stage] = (c[it.stage] ?? 0) + 1;
      if (!CLOSED_STAGES.includes(it.stage)) c[OPEN] += 1;
    }
    return c;
  }, [items]);

  const shown = useMemo(() => {
    const k = q.trim();
    return items.filter(
      (it) =>
        (filter === ALL || (filter === OPEN ? !CLOSED_STAGES.includes(it.stage) : it.stage === filter)) &&
        (!k || [it.customer, it.sales, it.support, it.fpm].some((v) => v.includes(k))),
    );
  }, [items, filter, q]);

  const groups = useMemo(() => {
    const g: { stage: string; rows: RenewalItem[] }[] = [];
    for (const it of shown) {
      const last = g[g.length - 1];
      if (last && last.stage === it.stage) last.rows.push(it);
      else g.push({ stage: it.stage, rows: [it] });
    }
    return g;
  }, [shown]);

  const current = selected !== null && selected !== NEW ? items.find((i) => i.id === selected) ?? null : null;
  const dueCount = data ? items.filter((i) => i.next_on && daysFrom(data.today, i.next_on) <= 0 && !CLOSED_STAGES.includes(i.stage)).length : 0;

  return (
    <div className={`rn-layout ${selected !== null ? "has-target" : ""}`}>
      <div className="rn-list">
        <div className="rn-filters" role="tablist" aria-label="分类">
          {[OPEN, ...(data?.stages ?? []), ALL].map((s) =>
            s === OPEN || s === ALL || counts[s] ? (
              <button key={s} role="tab" aria-selected={filter === s} className={filter === s ? "on" : ""} onClick={() => setFilter(s)}>
                {s}
                <span className="rn-count">{counts[s] ?? 0}</span>
              </button>
            ) : null,
          )}
        </div>
        <div className="rn-tools">
          <input className="group-search" placeholder="搜客户、销售、技术支持、FPM 项目" value={q} onChange={(e) => setQ(e.target.value)} />
          <button className="rn-btn primary" onClick={() => setSelected(NEW)}>新增客户</button>
        </div>
        {dueCount > 0 && <p className="rn-due-tip">{dueCount} 家到了约好的跟进日期</p>}
        {error && <p className="error pad">加载失败：{error}</p>}
        {!data && !error && <p className="empty pad">加载中…</p>}
        {data && shown.length === 0 && <p className="empty pad">{items.length ? "没有符合条件的客户" : "清单还是空的，点「新增客户」加一家"}</p>}
        <div className="rn-scroll">
          {data &&
            groups.map((g) => (
              <section key={g.stage}>
                {(filter === OPEN || filter === ALL) && (
                  <h4 className="rn-group">
                    {g.stage}
                    <span>{g.rows.length}</span>
                  </h4>
                )}
                <ul>
                  {g.rows.map((it) => (
                    <li key={it.id} className={selected === it.id ? "on" : ""} onClick={() => setSelected(it.id)}>
                      <div className="rn-li-top">
                        <span className="rn-li-name">{it.customer}</span>
                        {it.product !== "BI" && <span className="rn-prod">{it.product}</span>}
                        <Expire today={data.today} date={it.expire_on} />
                      </div>
                      <div className="rn-li-text">
                        {it.last_note ? (
                          <>
                            <time>{fmtTime(it.last_note.at).slice(5, 10)}</time> {it.last_note.body}
                          </>
                        ) : (
                          it.situation || it.next_step || "还没有跟进记录"
                        )}
                      </div>
                      <div className="rn-li-bottom">
                        <span>销售 {it.sales || "未填"}</span>
                        {it.support && <span>· 技术支持 {it.support}</span>}
                        <NextOn today={data.today} date={CLOSED_STAGES.includes(it.stage) ? null : it.next_on} />
                      </div>
                    </li>
                  ))}
                </ul>
              </section>
            ))}
        </div>
      </div>
      <section className="rn-detail">
        {selected === null && (
          <div className="empty pad rn-empty">
            <p>在左边选一家客户，改分类、约下次跟进，记下和销售沟通的情况。</p>
            <p className="muted">改分类、维保到期、下次跟进和下一步时，会自动记一条，回头能看到是谁什么时候改的。</p>
          </div>
        )}
        {selected === NEW && data && (
          <Detail key="new" item={null} stages={data.stages} today={data.today} onBack={() => setSelected(null)}
            onSaved={(it) => { load(); setSelected(it.id); }} onDeleted={() => {}} onNoted={() => {}} />
        )}
        {current && data && (
          <Detail key={current.id} item={current} stages={data.stages} today={data.today} onBack={() => setSelected(null)}
            onSaved={() => load()} onNoted={() => load()} onDeleted={() => { setSelected(null); load(); }} />
        )}
      </section>
    </div>
  );
}

interface DetailProps {
  item: RenewalItem | null;
  stages: string[];
  today: string;
  onBack: () => void;
  onSaved: (it: RenewalItem) => void;
  onNoted: () => void;
  onDeleted: () => void;
}

function Detail({ item, stages, today, onBack, onSaved, onNoted, onDeleted }: DetailProps) {
  const [form, setForm] = useState<RenewalFields>(item ? fieldsOf(item) : EMPTY);
  // 表单是照哪一版填的：保存时带这一版，期间别人改过（含加跟进）就会提示刷新，不会盖掉
  const [synced, setSynced] = useState({ fields: form, version: item?.version ?? 0 });
  const [saving, setSaving] = useState(false);
  const [err, setErr] = useState<string | null>(null);
  const [notes, setNotes] = useState<RenewalNote[] | null>(null);
  const [draft, setDraft] = useState("");
  const [noting, setNoting] = useState(false);

  // 列表刷新后（别处保存过），没在改的话跟着更新；正在改的留着，保存时按原来那一版核对
  const dirty = JSON.stringify(form) !== JSON.stringify(synced.fields);
  useEffect(() => {
    if (!item || dirty) return;
    const fields = fieldsOf(item);
    setForm(fields);
    setSynced({ fields, version: item.version });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [item?.version]);

  const loadNotes = useCallback(() => {
    if (item) fetchNotes(item.id).then(setNotes).catch((e: Error) => setErr(e.message));
  }, [item]);
  useEffect(() => {
    loadNotes();
  }, [item?.id, item?.version]); // eslint-disable-line react-hooks/exhaustive-deps

  const set = <K extends keyof RenewalFields>(k: K, v: RenewalFields[K]) => setForm((f) => ({ ...f, [k]: v }));
  const text = (k: keyof RenewalFields) => ({
    value: (form[k] as string | null) ?? "",
    onChange: (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => set(k, e.target.value as never),
  });
  const dateField = (k: "expire_on" | "next_on") => ({
    type: "date",
    value: form[k] ?? "",
    onChange: (e: React.ChangeEvent<HTMLInputElement>) => set(k, e.target.value || null),
  });

  const save = () => {
    if (!form.customer.trim()) {
      setErr("客户不能为空");
      return;
    }
    setSaving(true);
    setErr(null);
    (item ? updateRenewal(item.id, form, synced.version) : createRenewal(form))
      .then((it) => {
        const fields = fieldsOf(it);
        setForm(fields);
        setSynced({ fields, version: it.version });
        onSaved(it);
      })
      .catch((e: Error) => setErr(e.message))
      .finally(() => setSaving(false));
  };

  const submitNote = () => {
    if (!item || !draft.trim()) return;
    setNoting(true);
    addNote(item.id, draft)
      .then((r) => {
        setDraft("");
        // 只是自己刚加的这条让版本加了一：正在改的表单照样能存
        setSynced((s) => (s.version === r.version - 1 ? { ...s, version: r.version } : s));
        loadNotes();
        onNoted();
      })
      .catch((e: Error) => setErr(e.message))
      .finally(() => setNoting(false));
  };

  const remove = () => {
    if (!item || !window.confirm(`把「${item.customer}」从跟进清单里删掉？跟进记录会一起删除，不能恢复。`)) return;
    deleteRenewal(item.id, item.version).then(onDeleted).catch((e: Error) => setErr(e.message));
  };

  return (
    <div className="rn-d">
      <div className="rn-d-head">
        <button className="link rn-back" onClick={onBack}>‹ 返回</button>
        <h3>{item ? `${item.customer}${item.product !== "BI" ? ` · ${item.product}` : ""}` : "新增客户"}</h3>
        {item && <Expire today={today} date={item.expire_on} />}
        {item && <span className="rn-d-meta">{item.updated_by ? `${item.updated_by} 更新于 ${fmtTime(item.updated_at)}` : ""}</span>}
      </div>

      <div className="rn-d-body">
        <div className="rn-stage" role="radiogroup" aria-label="分类">
          {stages.map((s) => (
            <button key={s} role="radio" aria-checked={form.stage === s} className={form.stage === s ? "on" : ""} onClick={() => set("stage", s)}>
              {s}
            </button>
          ))}
        </div>

        <div className="rn-form">
          {!item && (
            <>
              <label>客户<input {...text("customer")} placeholder="客户简称，和客户清单一致" autoFocus /></label>
              <label>产品<input {...text("product")} /></label>
            </>
          )}
          <label>维保到期<input {...dateField("expire_on")} /></label>
          <label>到期依据<input {...text("expire_basis")} placeholder="续保合同、FPM、客户清单……" /></label>
          <label>销售<input {...text("sales")} /></label>
          <label>技术支持<input {...text("support")} /></label>
          <label className="wide">FPM 项目<input {...text("fpm")} placeholder="项目编号和名称" /></label>
          <label>下次跟进<input {...dateField("next_on")} /></label>
          <label>下一步<input {...text("next_step")} placeholder="比如：问销售续不续" /></label>
          <label className="wide">当前情况<textarea rows={2} {...text("situation")} /></label>
        </div>
        {err && <p className="error rn-err">{err}</p>}
        {(dirty || !item) && (
          <div className="rn-save">
            <button className="rn-btn primary" disabled={saving} onClick={save}>{saving ? "保存中…" : item ? "保存修改" : "加入清单"}</button>
            {item ? <button className="rn-btn" onClick={() => { const fields = fieldsOf(item); setForm(fields); setSynced({ fields, version: item.version }); }}>撤销修改</button> : <button className="rn-btn" onClick={onBack}>取消</button>}
          </div>
        )}

        {item && (
          <div className="rn-notes">
            <h4>跟进记录</h4>
            <div className="rn-compose">
              <textarea
                rows={3}
                placeholder="记下这次和销售沟通的情况，⌘/Ctrl + Enter 添加"
                value={draft}
                onChange={(e) => setDraft(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) submitNote();
                }}
              />
              <button className="rn-btn primary" disabled={noting || !draft.trim()} onClick={submitNote}>添加</button>
            </div>
            {notes === null && <p className="empty">加载中…</p>}
            {notes?.length === 0 && <p className="empty">还没有跟进记录</p>}
            <ol>
              {notes?.map((n) => (
                <li key={n.id} className={n.kind}>
                  <div className="rn-n-head">
                    <b>{n.author}</b>
                    <time>{fmtTime(n.at)}</time>
                  </div>
                  <div className="rn-n-body">{n.body}</div>
                </li>
              ))}
            </ol>
            <button className="link rn-del" onClick={remove}>从跟进清单删除</button>
          </div>
        )}
      </div>
    </div>
  );
}
