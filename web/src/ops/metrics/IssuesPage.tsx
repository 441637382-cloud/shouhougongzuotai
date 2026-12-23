import { useEffect, useMemo, useState } from "react";
import { CHANNEL_LABEL } from "../../api";
import { addDays, beijingDate } from "../data";
import { exportIssues, fetchIssueCustomers, fetchIssues, labelIssues, type IssueCustomer, type IssueItem, type IssueList } from "./api";
import { clock, dur, n, pct, slash, workTime } from "./format";
import "./metrics.css";

type Span = "year" | "thisYear" | "half" | "quarter" | "custom";
const SPANS: [Span, string][] = [["year", "近一年"], ["thisYear", "今年"], ["half", "近半年"], ["quarter", "近 3 个月"], ["custom", "自定义"]];

function spanRange(s: Span, today: string) {
  if (s === "thisYear") return { start: today.slice(0, 4) + "-01-01", end: today };
  const days = s === "year" ? 365 : s === "half" ? 182 : 91;
  return { start: addDays(today, -days + 1), end: today };
}

const SOURCE_LABEL: Record<IssueItem["source"], string> = { workbench: "工作台", record: "旧系统记录", ticket: "工单", task: "运维任务", workhour: "工时填报" };
const STATUS_TONE: Record<string, string> = { 已解决: "ok", 部分解决: "warn", 待跟进: "bad", 处理中: "warn" };
/** 一页画多少条：一年下来一家客户能有几百条，全画出来页面会卡；数据一次取回，翻页不用再等 */
const PAGE_SIZE = 50;

/** 从地址 #issues/客户名 取预选的客户（运营指标页「按客户」点过来的） */
const customerFromHash = () => (location.hash.startsWith("#issues/") ? decodeURIComponent(location.hash.slice(8)) : "");

export function CustomerList({ start, end, selected, onSelect }: { start: string; end: string; selected: string; onSelect: (c: string) => void }) {
  const [q, setQ] = useState("");
  const [list, setList] = useState<IssueCustomer[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    const t = setTimeout(() => {
      fetchIssueCustomers(start, end, q.trim())
        .then((r) => {
          if (!live) return;
          setList(r.customers);
          setError(null);
        })
        .catch((e: Error) => live && setError(e.message));
    }, q ? 250 : 0);
    return () => {
      live = false;
      clearTimeout(t);
    };
  }, [start, end, q]);
  return (
    <aside className="mx-customers">
      <input className="mx-search" placeholder="搜客户名" value={q} onChange={(e) => setQ(e.target.value)} aria-label="搜客户名" />
      {error && <p className="error">{error}</p>}
      {!list ? <p className="empty">加载中…</p> : !list.length ? <p className="empty">{q ? "没找到这个客户" : "这段时间没有客户问题"}</p> : (
        <ul>
          {list.map((c) => (
            <li key={c.customer}>
              <button className={c.customer === selected ? "on" : ""} onClick={() => onSelect(c.customer)}>
                <b>{c.customer}</b>
                <small>{c.issues + c.records ? `${n(c.issues + c.records)} 个问题` : "没有问题记录"}{c.tickets ? ` · ${c.tickets} 张工单` : ""}</small>
              </button>
            </li>
          ))}
        </ul>
      )}
    </aside>
  );
}

function IssueTable({ items, rows, excluded, onToggle, onToggleAll }: { items: IssueItem[]; rows: IssueItem[]; excluded: Set<string>; onToggle: (id: string) => void; onToggleAll: (all: boolean) => void }) {
  const all = items.every((i) => !excluded.has(i.id));
  return (
    <div className="stats-table-wrap">
      <table className="stats-table mx-issues">
        <thead>
          <tr>
            <th className="mx-check"><input type="checkbox" checked={all} aria-label="全部导出（所有页）" title="勾上或勾掉所有页的全部条目" onChange={() => onToggleAll(!all)} /></th>
            <th>日期</th>
            <th>产品 · 模块</th>
            <th>类别</th>
            <th>问题</th>
            <th>处理结果</th>
            <th>状态</th>
            <th>处理人</th>
            <th>工单</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((i) => {
            const off = excluded.has(i.id);
            return (
              <tr key={i.id} className={off ? "mx-off" : ""}>
                <td className="mx-check"><input type="checkbox" checked={!off} aria-label={off ? "加回导出" : "不导出这条"} onChange={() => onToggle(i.id)} /></td>
                <td className="ops-time">{i.date}<small className="ops-minor">{i.source === "workbench" && i.channel ? CHANNEL_LABEL[i.channel] : SOURCE_LABEL[i.source]}</small></td>
                <td>{i.product || "—"}{i.module && <small className="ops-minor">{i.module}</small>}</td>
                <td>{i.category || "—"}</td>
                <td className="mx-text" title={i.group_name ?? undefined}>{i.summary || "—"}</td>
                <td className="mx-text">{i.resolution || "—"}</td>
                <td><span className={`mx-status ${STATUS_TONE[i.status] ?? ""}`}>{i.status}</span>{i.first_response_seconds !== null && <small className="ops-minor">{dur(i.first_response_seconds)}回复</small>}</td>
                <td>{i.handler ?? "—"}{!!i.work_minutes && <small className="ops-minor">工时 {workTime(i.work_minutes)}</small>}</td>
                <td>{i.ticket ?? "—"}{i.ep && <small className="ops-minor">{i.ep}</small>}</td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

function Pager({ page, total, onPage }: { page: number; total: number; onPage: (p: number) => void }) {
  const pages = Math.ceil(total / PAGE_SIZE);
  if (pages <= 1) return null;
  const from = (page - 1) * PAGE_SIZE + 1;
  const to = Math.min(page * PAGE_SIZE, total);
  return (
    <div className="mx-pager">
      <span>第 {n(from)}–{n(to)} 条，共 {n(total)} 条</span>
      <button disabled={page <= 1} onClick={() => onPage(1)}>第一页</button>
      <button disabled={page <= 1} onClick={() => onPage(page - 1)}>上一页</button>
      <span className="mx-pager-at">{page} / {pages}</span>
      <button disabled={page >= pages} onClick={() => onPage(page + 1)}>下一页</button>
      <button disabled={page >= pages} onClick={() => onPage(pages)}>最后一页</button>
    </div>
  );
}

/** 运营看板 · 客户问题清单：一家客户一段时间里的问题和处理结果，续保时导出给客户 */
export default function IssuesPage() {
  const [today] = useState(() => beijingDate());
  const [span, setSpan] = useState<Span>("year");
  const [custom, setCustom] = useState(() => spanRange("year", beijingDate()));
  const [customer, setCustomer] = useState(customerFromHash);
  const [records, setRecords] = useState(true);
  const [handler, setHandler] = useState(true);
  const [data, setData] = useState<IssueList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [excluded, setExcluded] = useState<Set<string>>(new Set());
  const [page, setPage] = useState(1);
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);

  const range = span === "custom" ? custom : spanRange(span, today);
  const invalid = range.start > range.end;

  useEffect(() => {
    const sync = () => {
      const c = customerFromHash();
      if (c) setCustomer(c);
    };
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);

  useEffect(() => {
    if (!customer || invalid) return;
    let live = true;
    setLoading(true);
    fetchIssues(customer, range.start, range.end, records)
      .then((d) => {
        if (!live) return;
        setData(d);
        setError(null);
      })
      .catch((e: Error) => live && setError(e.message))
      .finally(() => live && setLoading(false));
    return () => {
      live = false;
    };
  }, [customer, range.start, range.end, records, invalid, attempt]);

  // 换客户或时间段时，之前勾掉的行不再算
  useEffect(() => setExcluded(new Set()), [customer, range.start, range.end]);
  // 换客户、时间段或旧记录开关后回到第一页
  useEffect(() => setPage(1), [customer, range.start, range.end, records]);

  const pick = (c: string) => {
    setCustomer(c);
    setData(null);
    setNotice("");
    history.replaceState(null, "", `#issues/${encodeURIComponent(c)}`);
  };
  const toggle = (id: string) =>
    setExcluded((s) => {
      const x = new Set(s);
      if (x.has(id)) x.delete(id);
      else x.add(id);
      return x;
    });
  const items = data && data.customer === customer ? data.items : [];
  const kept = useMemo(() => items.filter((i) => !excluded.has(i.id)), [items, excluded]);
  const pages = Math.max(1, Math.ceil(items.length / PAGE_SIZE));
  const at = Math.min(page, pages); // 刷新后条数变少，停在最后一页
  const rows = useMemo(() => items.slice((at - 1) * PAGE_SIZE, at * PAGE_SIZE), [items, at]);
  const turn = (p: number) => {
    setPage(p);
    document.querySelector(".mx-issues-main")?.scrollIntoView({ block: "start", behavior: "smooth" });
  };
  const s = data?.summary;

  const doExport = async () => {
    setBusy(true);
    setNotice("");
    try {
      const name = await exportIssues({ customer, start: range.start, end: range.end, records, handler, exclude: [...excluded] });
      setNotice(`已导出「${name}」`);
    } catch (e) {
      setNotice(`导出没成功：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };
  const doLabel = async () => {
    setBusy(true);
    try {
      const r = await labelIssues(customer, range.start, range.end);
      setNotice(r.queued ? `${r.queued} 个会话排进去整理了，一般几分钟，整理完点「刷新」` : "都已经整理过了");
    } catch (e) {
      setNotice(`没排进去：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="page-panel stats ops mx mx-issues-page">
      <div className="ops-status">
        <div className="ops-status-text">
          <b>客户问题处理清单</b>
          <span>选一家客户和时间段，看这段时间问过哪些问题、怎么处理的；续保时导出 Excel 给客户</span>
          <small>工作台接手前的问题来自旧售后系统的服务记录，运维任务和工时填报里另外登记的也在内，同一件事只算一条；勾掉的行不导出</small>
        </div>
      </div>

      <div className="ops-filters">
        <label className="ops-field">
          <span>时间段</span>
          <select value={span} onChange={(e) => {
            const v = e.target.value as Span;
            if (v === "custom") setCustom(range);
            setSpan(v);
          }}>
            {SPANS.map(([v, l]) => <option key={v} value={v}>{l}</option>)}
          </select>
        </label>
        {span === "custom" && (
          <>
            <label className="ops-field"><span>开始</span><input type="date" max={today} value={custom.start} onChange={(e) => e.target.value && setCustom((c) => ({ ...c, start: e.target.value }))} /></label>
            <label className="ops-field"><span>结束</span><input type="date" max={today} value={custom.end} onChange={(e) => e.target.value && setCustom((c) => ({ ...c, end: e.target.value }))} /></label>
          </>
        )}
        <label className="mx-toggle"><input type="checkbox" checked={records} onChange={(e) => setRecords(e.target.checked)} />带上旧系统记录和工时登记</label>
        <label className="mx-toggle"><input type="checkbox" checked={handler} onChange={(e) => setHandler(e.target.checked)} />导出带处理人</label>
        <span className="ops-range">{slash(range.start)} — {slash(range.end)}</span>
      </div>

      {invalid && <p className="ops-alert" role="alert">结束日期不能早于开始日期，请调整时间段。</p>}

      <div className="mx-issues-layout">
        <CustomerList start={range.start} end={range.end} selected={customer} onSelect={pick} />
        <section className="mx-issues-main">
          {!customer ? (
            <p className="empty pad">从左边选一家客户</p>
          ) : error && !data ? (
            <p className="error pad">清单没能加载：{error} <button className="link inline" onClick={() => setAttempt((v) => v + 1)}>重新加载</button></p>
          ) : !data || data.customer !== customer ? (
            <p className="empty pad">正在整理 {customer} 的问题…</p>
          ) : (
            <div className={`mx-body ${loading ? "loading" : ""}`}>
              <div className="ops-row-between">
                <div className="mx-customer-head">
                  <h3>{data.customer}</h3>
                  <span className="ops-minor">
                    {[data.profile.level, data.profile.business_status, data.profile.purchased?.join("、")].filter(Boolean).join(" · ")}
                    {data.groups.length > 0 && ` · ${data.groups.length} 个群`}
                  </span>
                </div>
                <div className="mx-actions">
                  <button className="refresh-btn" disabled={loading} onClick={() => setAttempt((v) => v + 1)}>刷新</button>
                  <button className="refresh-btn" title="用这家客户、这个时间段生成给客户的维保服务报告"
                    onClick={() => { location.hash = `#report/${encodeURIComponent(customer)}/new?start=${range.start}&end=${range.end}&records=${records ? 1 : 0}`; }}>
                    生成维保报告
                  </button>
                  <button className="primary" disabled={busy || !kept.length} onClick={doExport}>
                    {busy ? "正在生成…" : `导出 Excel（${kept.length} 条）`}
                  </button>
                </div>
              </div>
              {notice && <p className="ops-note" role="status">{notice}</p>}
              {data.unlabeled > 0 && (
                <p className="ops-alert">
                  有 {data.unlabeled} 个会话 AI 还没整理好，下面先用客户原话和回复、或上次整理的结果显示（会话结束后一般几分钟内自动整理）。
                  <button className="link inline" disabled={busy} onClick={doLabel}>现在整理</button>
                </p>
              )}
              {s && (
                <div className="tiles mx-tiles small">
                  <div className="tile ops-tile hero"><span className="tile-label">问题</span><b className="tile-value">{n(s.total)}</b>
                    <span className="tile-sub mx-parts">
                      {([["工作台", s.workbench], ["旧系统", s.records], ["运维任务", s.tasks], ["工时填报", s.workhours]] as const)
                        .filter(([, c], i) => i < 2 || c > 0).map(([label, c]) => <span key={label}>{label} {n(c)}</span>)}
                    </span></div>
                  <div className="tile ops-tile"><span className="tile-label">已解决</span><b className="tile-value">{n(s.resolved)}</b>
                    <span className="tile-sub">{s.total > s.unknown ? pct(s.resolved / (s.total - s.unknown)) : "—"} · 部分解决 {n(s.partial)}{s.unknown > 0 && ` · 未登记 ${n(s.unknown)}`}</span></div>
                  <div className="tile ops-tile"><span className="tile-label">待跟进</span><b className="tile-value">{n(s.pending)}</b>
                    <span className="tile-sub">关联工单 {n(s.tickets)} 张</span></div>
                  <div className="tile ops-tile"><span className="tile-label">首次响应（中位数）</span><b className="tile-value">{dur(s.first_response_median)}</b>
                    <span className="tile-sub">工作台接的问题，自然时间</span></div>
                </div>
              )}
              {s && (s.by_category.length > 0 || s.by_product.length > 0) && (
                <div className="mx-chips">
                  {s.by_product.map((c) => <span key={"p" + c.key} className="mx-chip">{c.key || "没分出产品"} <b>{c.count}</b></span>)}
                  {s.by_category.map((c) => <span key={"c" + c.key} className="mx-chip alt">{c.key || "没分类"} <b>{c.count}</b></span>)}
                </div>
              )}
              {items.length ? (
                <>
                  <IssueTable items={items} rows={rows} excluded={excluded}
                    onToggle={toggle}
                    onToggleAll={(on) => setExcluded(on ? new Set() : new Set(items.map((i) => i.id)))} />
                  <Pager page={at} total={items.length} onPage={turn} />
                </>
              ) : (
                <p className="empty pad">这段时间没有问题记录</p>
              )}
              <p className="ops-foot">
                导出的 Excel 有「问题清单」和「汇总」两页，按日期从早到晚排；不含内部备注、群号和 EP 编号。
                {excluded.size > 0 && ` 已勾掉 ${excluded.size} 条不导出。`}
                {data.items.length > 0 && ` 最近一条 ${clock(data.items[0].at)}。`}
              </p>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
