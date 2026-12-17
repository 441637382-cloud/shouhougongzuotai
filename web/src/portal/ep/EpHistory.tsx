// 工单页的「EP 历史」：查 EP 里以前提过的工单（旧运维门户的工单检索），左边结果、右边看匹配说明和打开 EP
import { useEffect, useRef, useState, type ReactNode } from "react";
import { fmtDateTime } from "../api";
import { EP_QUERY_MAX, searchEp, sendEpFeedback, type EpIssue, type EpSearchResult } from "./api";
import "../portal.css";
import "./ep.css";

const PAGE = 20;

interface Props {
  /** 工单页的视图切换（我的 / 本组 / … / EP 历史），放在列表最上面 */
  tabs: ReactNode;
  notify: (text: string) => void;
  /** 从工单详情点「查 EP 历史」带过来的关键词；key 变了就重新查 */
  preset: { q: string; key: number } | null;
}

/** 输入的整个就是一个 EP 单号（Task-293881）或一条 EP 链接（地址里带单号）：返回单号，否则 null。
 * 旧系统检索会把「Task」也当关键词，按单号查时只留单号对得上的；整条链接直接查会什么都查不到（泡泡 #64 #65 姜瑜）。 */
export function epIdOf(q: string): string | null {
  const s = q.trim();
  if (!s || /\s/.test(s)) return null;
  const id = /^[A-Za-z]+-\d+$/.test(s) ? s : /^https?:\/\//i.test(s) ? s.match(/(?:^|[/=#?&])([A-Za-z]+-\d+)(?=$|[/?#&])/)?.[1] : null;
  return id ?? null;
}

/** EP 同步过来的时间有的不带时区（就是北京时间），原样显示到分钟 */
function fmtTime(s?: string) {
  if (!s) return "";
  const m = s.match(/^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(:\d{2}(\.\d+)?)?$/);
  return m ? `${m[1]} ${m[2]}` : fmtDateTime(s);
}

export default function EpHistory({ tabs, notify, preset }: Props) {
  const [draft, setDraft] = useState("");
  const [result, setResult] = useState<EpSearchResult | null>(null);
  const [items, setItems] = useState<EpIssue[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [marked, setMarked] = useState<Record<string, "like" | "wrong_result">>({});
  // 按单号查：只列单号正好对得上的，all 为真时再列相关的其它单
  const [exact, setExact] = useState<{ id: string; all: boolean } | null>(null);
  const seq = useRef(0);

  const search = (q: string, offset = 0) => {
    q = q.trim();
    if (!q) return;
    if (!offset) {
      const id = epIdOf(q);
      setExact(id ? { id, all: false } : null);
      if (id && id !== q) setDraft(id); // 贴的是链接：框里换成单号，看得出按什么查的
      q = id ?? q;
    }
    const n = ++seq.current;
    setLoading(true);
    setError(null);
    if (!offset) setSelected(null);
    searchEp(q, offset, PAGE)
      .then((r) => {
        if (n !== seq.current) return;
        setResult(r);
        setItems((prev) => (offset ? [...prev, ...(r.items ?? [])] : (r.items ?? [])));
        if (!offset) setMarked({});
      })
      .catch((e: Error) => n === seq.current && setError(e.message))
      .finally(() => n === seq.current && setLoading(false));
  };

  useEffect(() => {
    if (!preset) return;
    setDraft(preset.q.slice(0, EP_QUERY_MAX));
    search(preset.q);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [preset?.key]);

  const feedback = (type: "click" | "open" | "like" | "wrong_result", i: number) => {
    if (!result) return;
    const it = items[i];
    sendEpFeedback(result, type, it, i + 1)
      .then(() => {
        if (type === "like" || type === "wrong_result") {
          setMarked((m) => ({ ...m, [it.issue_id]: type }));
          notify(type === "like" ? "已记下：有用" : "已记下：不相关，以后会往后排");
        }
      })
      .catch((e: Error) => type !== "click" && type !== "open" && notify(`没记上：${e.message}`));
  };

  const pick = (i: number) => {
    setSelected(i);
    feedback("click", i);
  };

  // 旧系统只按评分排前一段，再往后不给翻
  const reachable = result ? (result.rank_window_limited ? Math.min(result.total, result.rank_window_total ?? result.total) : result.total) : 0;
  const cur = selected === null ? null : items[selected];
  const rows = items.map((it, i) => ({ it, i }));
  const hits = exact ? rows.filter(({ it }) => it.issue_id.toLowerCase() === exact.id.toLowerCase()) : [];
  const onlyHits = !!exact && !exact.all && hits.length > 0;
  const shownRows = onlyHits ? hits : rows;

  return (
    <div className={`tk-layout ${cur ? "has-target" : ""}`}>
      <div className="tk-list">
        {tabs}
        <form
          className="tk-list-tools"
          onSubmit={(e) => {
            e.preventDefault();
            search(draft);
          }}
        >
          <input className="group-search" placeholder="EP 单号、标题关键词或问题描述" maxLength={EP_QUERY_MAX} value={draft} onChange={(e) => setDraft(e.target.value)} />
          <button className="tk-btn primary" disabled={loading || !draft.trim()}>查询</button>
        </form>
        <div className="tk-state">
          {result && !error && result.total > 0 && onlyHits && (
            <span className="muted">
              按单号 {exact!.id} 找到 {hits.length} 条{" "}
              <button className="link" onClick={() => setExact({ ...exact!, all: true })}>看相关的其它单</button>
            </span>
          )}
          {result && !error && result.total > 0 && !onlyHits && (
            <span className="muted">
              {exact && !loading && !hits.length && `没有单号正好是 ${exact.id} 的，下面是按相关度查到的；`}
              {result.total} 条{result.rank_window_limited && result.total > reachable ? `，按相关度显示前 ${reachable} 条` : ""}
            </span>
          )}
        </div>
        {error && <p className="error pad">查询失败：{error}</p>}
        {result && !error && items.length === 0 && !loading && (
          <div className="empty pad ep-none">
            <p>没查到。换个说法，或者只留关键词试试。</p>
            <button
              className="link"
              onClick={() =>
                sendEpFeedback(result, "no_result_expected")
                  .then(() => notify("已记下这次没查到"))
                  .catch((e: Error) => notify(`没记上：${e.message}`))
              }
            >
              这个应该能查到
            </button>
          </div>
        )}
        <ul>
          {shownRows.map(({ it, i }) => (
            <li key={`${it.issue_id}-${i}`} className={selected === i ? "on" : ""} onClick={() => pick(i)}>
              <div className="tk-li-title">{it.issue_name}</div>
              <div className="ep-li-meta">
                <span className="ep-id">{it.issue_id}</span>
                {(it.tags ?? []).slice(0, 2).map((t) => (
                  <span key={t} className="pt-tag">{t}</span>
                ))}
                <time>{fmtTime(it.source_updated_time || it.indexed_at)}</time>
              </div>
            </li>
          ))}
          {result && !onlyHits && items.length > 0 && items.length < reachable && (
            <li className="pt-more-li">
              <button className="link" disabled={loading} onClick={() => search(result.query, items.length)}>
                {loading ? "加载中…" : `再看 ${Math.min(PAGE, reachable - items.length)} 条`}
              </button>
            </li>
          )}
        </ul>
        {loading && !items.length && <p className="empty pad">查询中…</p>}
      </div>
      <section className="tk-detail">
        {!cur && (
          <div className="empty pad tk-empty">
            <p>在左边输入关键词，查 EP 里以前提过的工单。</p>
            <p className="muted">也可以在工单详情的「…」里点「查 EP 历史」</p>
          </div>
        )}
        {cur && selected !== null && (
          <div className="tk-d">
            <div className="tk-d-head">
              <button className="link back" onClick={() => setSelected(null)}>‹ 查询结果</button>
              <div className="tk-d-title">
                <span className="tk-no">{cur.issue_id}</span>
                <h3>{cur.issue_name}</h3>
              </div>
              <p className="tk-d-meta">
                {fmtTime(cur.source_updated_time || cur.indexed_at) && <span>更新于 {fmtTime(cur.source_updated_time || cur.indexed_at)}</span>}
                <span>相关度 {Math.round((cur.score || 0) * 100)}%</span>
              </p>
            </div>
            <div className="tk-d-bar">
              {cur.issue_url ? (
                <a className="tk-btn primary" href={cur.issue_url} target="_blank" rel="noreferrer" onClick={() => feedback("open", selected)}>
                  到 EP 里看
                </a>
              ) : (
                <span className="muted">这张单没有同步到 EP 地址</span>
              )}
              <div className="tk-d-side">
                <button className={`tk-btn ${marked[cur.issue_id] === "like" ? "ep-on" : ""}`} onClick={() => feedback("like", selected)}>有用</button>
                <button className={`tk-btn ${marked[cur.issue_id] === "wrong_result" ? "ep-on" : ""}`} onClick={() => feedback("wrong_result", selected)}>不相关</button>
              </div>
            </div>
            <div className="tk-d-scroll">
              {cur.reason && (
                <div className="tk-sec">
                  <h4>为什么查到它</h4>
                  <p className="ep-reason">{cur.reason}</p>
                  {!!cur.matched_keywords?.length && (
                    <div className="ep-tags">
                      {cur.matched_keywords.slice(0, 12).map((k) => (
                        <span key={k} className="pt-tag kw">{k}</span>
                      ))}
                    </div>
                  )}
                </div>
              )}
              {!!cur.tags?.length && (
                <div className="tk-sec">
                  <h4>标签</h4>
                  <div className="ep-tags">
                    {cur.tags.map((t) => (
                      <span key={t} className="pt-tag">{t}</span>
                    ))}
                  </div>
                </div>
              )}
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
