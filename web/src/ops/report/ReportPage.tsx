// 运营看板 · 维保报告（#report）：选客户生成报告、翻这家客户往年的报告；打开一份可以改字、隐藏指标，下载 Word、打印存 PDF、带上问题明细 Excel。
import { useEffect, useState } from "react";
import { addDays, beijingDate } from "../data";
import { CustomerList } from "../metrics/IssuesPage";
import { exportIssues } from "../metrics/api";
import { clock, slash } from "../metrics/format";
import "../metrics/metrics.css";
import {
  createReport, deleteReport, downloadWord, fetchReport, listReports, refreshReport, saveReport,
  type MaintenanceReport, type ReportContent, type ReportList, type ReportMeta,
} from "./api";
import { svgToPng } from "./charts";
import ReportDoc from "./ReportDoc";
import "./report.css";

interface Route {
  customer: string;
  id: string;
  create: { start: string; end: string; records: boolean } | null;
}

/** #report、#report/客户、#report/客户/new?start=&end=&records=（客户问题清单点过来的）、#report/客户/报告编号 */
export function parseRoute(hash: string): Route {
  const [path, query = ""] = hash.replace(/^#report\/?/, "").split("?");
  const [c = "", second = ""] = path.split("/");
  const customer = decodeURIComponent(c);
  if (second === "new") {
    const q = new URLSearchParams(query);
    const start = q.get("start") || "";
    const end = q.get("end") || "";
    return { customer, id: "", create: start && end ? { start, end, records: q.get("records") !== "0" } : null };
  }
  return { customer, id: second ? decodeURIComponent(second) : "", create: null };
}

const go = (customer = "", id = "") =>
  (location.hash = "#report" + (customer ? `/${encodeURIComponent(customer)}` : "") + (id ? `/${encodeURIComponent(id)}` : ""));

const STATUS_LABEL = { draft: "草稿", final: "已定稿" } as const;

function ReportRows({ reports, showCustomer, onDeleted }: { reports: ReportMeta[]; showCustomer: boolean; onDeleted: () => void }) {
  const [armed, setArmed] = useState("");
  const [error, setError] = useState("");
  const remove = async (r: ReportMeta) => {
    if (armed !== r.id) return setArmed(r.id);
    try {
      await deleteReport(r.id);
      onDeleted();
    } catch (e) {
      setError(`没删掉：${(e as Error).message}`);
    }
    setArmed("");
  };
  if (!reports.length) return <p className="empty pad">{showCustomer ? "还没有生成过维保报告，从左边选一家客户开始" : "这家客户还没有生成过维保报告"}</p>;
  return (
    <div className="stats-table-wrap">
      {error && <p className="error">{error}</p>}
      <table className="stats-table mr-reports">
        <thead>
          <tr>{showCustomer && <th>客户</th>}<th>报告</th><th>服务期</th><th>状态</th><th>生成</th><th>最后修改</th><th /></tr>
        </thead>
        <tbody>
          {reports.map((r) => (
            <tr key={r.id}>
              {showCustomer && <td>{r.customer}</td>}
              <td><button className="link inline" onClick={() => go(r.customer, r.id)}>{r.title}</button></td>
              <td className="ops-time">{slash(r.start)} — {slash(r.end)}</td>
              <td><span className={`mx-status ${r.status === "final" ? "ok" : ""}`}>{STATUS_LABEL[r.status]}</span></td>
              <td className="ops-time">{r.created_by}<small className="ops-minor">{clock(r.created_at)}</small></td>
              <td className="ops-time">{r.updated_by ?? "—"}<small className="ops-minor">{r.updated_by ? clock(r.updated_at) : ""}</small></td>
              <td className="mr-row-actions">
                <button className="refresh-btn" onClick={() => go(r.customer, r.id)}>打开</button>
                <button className={`refresh-btn ${armed === r.id ? "danger" : ""}`} onClick={() => remove(r)} onBlur={() => setArmed("")}>
                  {armed === r.id ? "再点一次删除" : "删除"}
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function CustomerReports({ customer, create }: { customer: string; create: Route["create"] }) {
  const [list, setList] = useState<ReportList | null>(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [period, setPeriod] = useState<{ start: string; end: string } | null>(create);
  const [records, setRecords] = useState(create?.records ?? true);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const today = beijingDate();

  useEffect(() => {
    let live = true;
    listReports(customer)
      .then((r) => {
        if (!live) return;
        setList(r);
        setError("");
        setPeriod((p) => p ?? (r.suggested ? { start: r.suggested.start, end: r.suggested.end } : { start: addDays(today, -364), end: today }));
      })
      .catch((e: Error) => live && setError(e.message));
    return () => {
      live = false;
    };
  }, [customer, attempt, today]);

  const generate = async () => {
    if (!period) return;
    setBusy(true);
    setNotice("");
    try {
      const r = await createReport({ customer, start: period.start, end: period.end, records });
      go(customer, r.id);
    } catch (e) {
      setNotice(`没生成出来：${(e as Error).message}`);
      setBusy(false);
    }
  };
  const invalid = !!period && period.start > period.end;
  const suggested = list?.suggested;

  return (
    <div className="mx-body">
      <div className="mx-customer-head"><h3>{customer}</h3><span className="ops-minor">维保报告</span></div>
      <div className="mr-create">
        <b>生成一份新报告</b>
        <div className="ops-filters">
          <label className="ops-field"><span>服务期开始</span>
            <input type="date" max={today} value={period?.start ?? ""} onChange={(e) => e.target.value && setPeriod((p) => ({ end: p?.end ?? today, start: e.target.value }))} /></label>
          <label className="ops-field"><span>服务期结束</span>
            <input type="date" max={today} value={period?.end ?? ""} onChange={(e) => e.target.value && setPeriod((p) => ({ start: p?.start ?? today, end: e.target.value }))} /></label>
          <label className="mx-toggle"><input type="checkbox" checked={records} onChange={(e) => setRecords(e.target.checked)} />带上旧系统记录和工时登记</label>
          <div className="mx-actions">
            <button className="primary" disabled={busy || !period || invalid} onClick={generate}>{busy ? "正在生成…" : "生成报告"}</button>
          </div>
        </div>
        <small className="ops-minor">
          {create ? "服务期按客户问题清单里选的时间段。" : suggested ? `默认服务期：${suggested.basis}。` : ""}
          {busy ? "正在取数、让 AI 挑重点事项和写建议，一般半分钟左右，别关页面。" : "生成后是草稿，数字和 AI 写的文字都能改，改好再定稿发给客户。"}
        </small>
        {invalid && <p className="ops-alert" role="alert">结束日期不能早于开始日期。</p>}
        {notice && <p className="error" role="status">{notice}</p>}
      </div>
      <b className="mr-list-title">历史报告</b>
      {error ? <p className="error pad">报告列表没能加载：{error} <button className="link inline" onClick={() => setAttempt((v) => v + 1)}>重新加载</button></p>
        : !list ? <p className="empty pad">加载中…</p>
        : <ReportRows reports={list.reports} showCustomer={false} onDeleted={() => setAttempt((v) => v + 1)} />}
    </div>
  );
}

function AllReports() {
  const [list, setList] = useState<ReportList | null>(null);
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let live = true;
    listReports("").then((r) => live && setList(r)).catch((e: Error) => live && setError(e.message));
    return () => {
      live = false;
    };
  }, [attempt]);
  return (
    <div className="mx-body">
      <b className="mr-list-title">所有客户的维保报告</b>
      {error ? <p className="error pad">{error}</p> : !list ? <p className="empty pad">加载中…</p>
        : <ReportRows reports={list.reports} showCustomer onDeleted={() => setAttempt((v) => v + 1)} />}
    </div>
  );
}

function ReportView({ id, customer }: { id: string; customer: string }) {
  const [report, setReport] = useState<MaintenanceReport | null>(null);
  const [content, setContent] = useState<ReportContent | null>(null);
  const [dirty, setDirty] = useState(false);
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState("");
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);

  useEffect(() => {
    let live = true;
    fetchReport(id)
      .then((r) => {
        if (!live) return;
        setReport(r);
        setContent(r.content);
        setDirty(false);
        setError("");
        setEditing(r.status === "draft");
      })
      .catch((e: Error) => live && setError(e.message));
    return () => {
      live = false;
    };
  }, [id, attempt]);

  useEffect(() => {
    if (!dirty) return;
    const warn = (e: BeforeUnloadEvent) => e.preventDefault();
    window.addEventListener("beforeunload", warn);
    return () => window.removeEventListener("beforeunload", warn);
  }, [dirty]);

  if (error && !report) return <p className="error pad">报告没能打开：{error} <button className="link inline" onClick={() => setAttempt((v) => v + 1)}>重新加载</button>　<button className="link inline" onClick={() => go(customer)}>回到列表</button></p>;
  if (!report || !content) return <p className="empty pad">正在打开报告…</p>;

  const run = async (label: string, job: () => Promise<string | void>) => {
    setBusy(label);
    setNotice("");
    try {
      const msg = await job();
      if (msg) setNotice(msg);
    } catch (e) {
      setNotice(`${label}没成功：${(e as Error).message}`);
    } finally {
      setBusy("");
    }
  };
  const apply = (r: MaintenanceReport) => {
    setReport(r);
    setContent(r.content);
    setDirty(false);
  };
  const save = async (status?: MaintenanceReport["status"]) => {
    const r = await saveReport(report.id, { version: report.version, content, status });
    apply(r);
    return r;
  };
  const charts = async () => {
    const out: Record<string, string> = {};
    for (const fig of document.querySelectorAll<HTMLElement>(".mr-doc [data-chart]")) {
      const svg = fig.querySelector("svg");
      if (svg && fig.dataset.chart) out[fig.dataset.chart] = await svgToPng(svg);
    }
    return out;
  };
  const final = report.status === "final";

  return (
    <div className="page-panel stats ops mx mr-view">
      <div className="mr-toolbar">
        <button className="refresh-btn" disabled={!!busy} onClick={() => (dirty ? run("保存", async () => { await save(); go(report.customer); }) : go(report.customer))}>
          ← {report.customer} 的报告
        </button>
        <span className={`mx-status ${final ? "ok" : ""}`}>{final ? "已定稿" : "草稿"}</span>
        {dirty && <span className="mr-dirty">有改动没保存</span>}
        <span className="mr-spacer" />
        {!final && (
          <button className="refresh-btn" onClick={() => setEditing((v) => !v)}>{editing ? "预览（客户看到的样子）" : "编辑"}</button>
        )}
        {!final && <button className="refresh-btn" disabled={!!busy || !dirty} onClick={() => run("保存", async () => { await save(); return "已保存"; })}>保存</button>}
        {!final && (
          <button className="refresh-btn" disabled={!!busy} title="数字换成现在系统里的，文字不动"
            onClick={() => run("重新取数", async () => {
              // 先保存的话版本号已经 +1，要用保存回来的版本，不然后台按旧版本回 409
              const version = dirty ? (await save()).version : report.version;
              apply(await refreshReport(report.id, version));
              return "数字已更新，文字没动";
            })}>
            重新取数
          </button>
        )}
        <button className="refresh-btn" disabled={!!busy}
          onClick={() => run(final ? "改回草稿" : "定稿", async () => { await save(final ? "draft" : "final"); setEditing(final); return final ? "已改回草稿，可以接着改" : "已定稿，往年报告里能翻到这一份"; })}>
          {final ? "改回草稿" : "定稿"}
        </button>
        <button className="refresh-btn" disabled={!!busy}
          onClick={() => run("打印", async () => { setEditing(false); await new Promise((r) => setTimeout(r, 50)); window.print(); })}>
          打印 / 存 PDF
        </button>
        <button className="refresh-btn" disabled={!!busy}
          onClick={() => run("导出问题明细", async () => `已导出「${await exportIssues({ customer: report.customer, start: report.start, end: report.end, records: report.data.issues.records + (report.data.issues.workhours ?? 0) > 0, tasks: false, handler: false, exclude: [] })}」`)}>
          问题明细 Excel
        </button>
        <div className="mx-actions">
          <button className="primary" disabled={!!busy}
            onClick={() => run("下载 Word", async () => {
              const r = dirty ? await save() : report;
              const was = editing;
              setEditing(false);
              await new Promise((res) => setTimeout(res, 50));
              const name = await downloadWord(r, await charts());
              setEditing(was);
              return `已下载「${name}」`;
            })}>
            {busy === "下载 Word" ? "正在生成…" : "下载 Word"}
          </button>
        </div>
      </div>
      {(notice || busy) && <p className="ops-note" role="status">{busy ? `正在${busy}…` : notice}</p>}
      {!report.data.ops.ok && (
        <p className="ops-alert">运维任务、版本升级没能从旧售后系统取到{report.data.ops.note ? `（${report.data.ops.note}）` : ""}，报告里先不含这部分，稍后点「重新取数」。</p>
      )}
      {editing && <p className="mr-tip">正在编辑：灰框里的字都能直接改；「隐藏」的指标和章节客户看不到；改完记得保存。最后有工时折算标准，改了数字会跟着变。</p>}
      <div className="mr-paper">
        <ReportDoc report={report} content={content} editing={editing && !final} onChange={(c) => { setContent(c); setDirty(true); }} />
      </div>
    </div>
  );
}

/** 运营看板 · 维保报告 */
export default function ReportPage() {
  const [route, setRoute] = useState<Route>(() => parseRoute(location.hash));
  const [today] = useState(() => beijingDate());
  useEffect(() => {
    const sync = () => setRoute(parseRoute(location.hash));
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);
  if (route.id) return <ReportView key={route.id} id={route.id} customer={route.customer} />;
  return (
    <div className="page-panel stats ops mx mr-page">
      <div className="ops-status">
        <div className="ops-status-text">
          <b>维保报告</b>
          <span>客户续保时给客户的服务报告：这段时间处理了哪些问题、投入多少工时、做了哪些运维和主动服务、明年的建议</span>
          <small>生成后可以改字、隐藏不想给客户看的数字，下载 Word 或存 PDF；每次生成都会留下来，往年的报告在这里翻</small>
        </div>
      </div>
      <div className="mx-issues-layout">
        <CustomerList start={addDays(today, -364)} end={today} selected={route.customer} onSelect={(c) => go(c)} />
        <section className="mx-issues-main">
          {route.customer ? <CustomerReports key={route.customer + (route.create ? "new" : "")} customer={route.customer} create={route.create} /> : <AllReports />}
        </section>
      </div>
    </div>
  );
}
