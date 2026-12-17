import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  EVAL_AREAS,
  fetchEvalResults,
  fetchEvalRun,
  fetchEvalRuns,
  fetchEvalSets,
  fetchEvalTrend,
  fetchEvalVersions,
  importEvalSet,
  refreshEvalSet,
  startEval,
  stopEval,
  type EvalArea,
  type EvalBucket,
  type EvalResult,
  type EvalRun,
  type EvalRunDetail,
  type EvalSet,
  type EvalSetVersion,
  type EvalTrendPoint,
  type Staff,
} from "./api";
import { KIND as KNOWLEDGE_KIND } from "./Knowledge";
import LineChart, { type Series } from "./ops/LineChart";

const pct = (n: number, d: number) => (d ? `${Math.round((n / d) * 100)}%` : "—");
const rate = (b?: EvalBucket) => (b && b.done ? b.passed / b.done : null);
const AREA_LABEL: Record<EvalArea, string> = { "BI+知数": "有数 + 知数", 数据中台: "数据中台", 通用: "通用" };
const WEEKDAY = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
const RETIRE_LABEL: Record<string, string> = { 长期全对: "连续几轮都答对", 超出上限: "超出上限、题最旧", 知识已下架: "对应知识已下架", 导入时停用: "导入时停用", 收尾话: "客户只是道谢、说好了，不用回复", 题答对不上: "同事回复的是更早的问题" };
/** 得分趋势三条线：颜色见 styles.css 的 --eval-bi / --eval-ed / --eval-gen（已过色盲区分校验） */
const TREND_SERIES: (Series & { area: EvalArea })[] = [
  { key: "bi", area: "BI+知数", label: "有数 + 知数", color: "var(--eval-bi)" },
  { key: "ed", area: "数据中台", label: "数据中台", color: "var(--eval-ed)" },
  { key: "gen", area: "通用", label: "通用", color: "var(--eval-gen)" },
];
const STATUS_LABEL: Record<string, string> = { running: "进行中", stopping: "正在停止", stopped: "已停止", done: "已完成" };
/** 题目里附的数字人当时的回答：答对类是被认可的，答错类是有问题的那条 */
const REFERENCE_LABEL: Record<string, string> = {
  确认答对: "数字人当时的回答（被认可）",
  多人问过: "数字人当时的回答（被认可）",
  确认答错: "数字人当时的回答（被点踩的那条）",
  被追问纠正: "数字人当时的回答（被纠正的那条）",
  数字人自认没覆盖: "数字人当时的回答",
};
const active = (r?: EvalRun | null) => !!r && (r.status === "running" || r.status === "stopping");

function when(iso: string) {
  const d = new Date(iso);
  return `${d.getMonth() + 1}月${d.getDate()}日 ${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

function day(iso: string) {
  const d = new Date(iso);
  return `${d.getMonth() + 1}月${d.getDate()}日`;
}

function bucket(list: EvalBucket[] | undefined, area: EvalArea) {
  return list?.find((b) => b.area === area);
}

/** 和上一轮比，答对率高了还是低了几个百分点 */
function delta(now?: EvalBucket, before?: EvalBucket) {
  const a = rate(now);
  const b = rate(before);
  if (a === null || b === null) return null;
  return Math.round((a - b) * 100);
}

function VerdictBadge({ r }: { r: EvalResult }) {
  if (!r.done) return <span className="badge muted">未跑</span>;
  if (r.error) return <span className="badge err" title={r.error}>没生成</span>;
  if (!r.verdict) return <span className="badge muted" title={r.verdict_reason ?? ""}>没打分</span>;
  const tone = r.passed ? "ok" : r.verdict === "部分对" ? "warn" : r.verdict === "没答上" ? "muted" : "err";
  return <span className={`badge ${tone}`}>{r.verdict}</span>;
}

function Tile({ label, value, sub, tone }: { label: string; value: string; sub: string; tone?: string }) {
  return (
    <div className={`tile ${tone ?? ""}`}>
      <span className="tile-label">{label}</span>
      <b className="tile-value">{value}</b>
      <span className="tile-sub">{sub}</span>
    </div>
  );
}

function StartDialog({ set, onClose, onStarted }: {
  set: EvalSet;
  onClose: () => void;
  onStarted: (r: EvalRun) => void;
}) {
  const [area, setArea] = useState<EvalArea | "all">("all");
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const count = area === "all" ? set.total : set.areas[area] ?? 0;
  // 每道题起草 + 打分大约 12 秒，同时跑 2 道
  const minutes = Math.max(1, Math.round((count * 6) / 60));

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      onStarted(await startEval(set.name, area === "all" ? null : [area], note.trim()));
    } catch (err) {
      setError((err as Error).message);
      setBusy(false);
    }
  };

  return (
    <div className="dialog-mask" onMouseDown={(e) => e.target === e.currentTarget && onClose()}>
      <form className="dialog eval-dialog" onSubmit={submit}>
        <h3>开始一轮评测</h3>
        <fieldset className="eval-scope">
          <legend>跑哪些题</legend>
          <label className="radio">
            <input type="radio" checked={area === "all"} onChange={() => setArea("all")} />
            全部 <small>{set.total} 道</small>
          </label>
          {EVAL_AREAS.filter((a) => set.areas[a]).map((a) => (
            <label key={a} className="radio">
              <input type="radio" checked={area === a} onChange={() => setArea(a)} />
              只跑{AREA_LABEL[a]} <small>{set.areas[a]} 道</small>
            </label>
          ))}
        </fieldset>
        <label>
          这一轮改了什么（选填，方便以后对比）
          <input value={note} maxLength={500} placeholder="如：换成 deepseek-flash；补了中台知识" onChange={(e) => setNote(e.target.value)} />
        </label>
        <p className="eval-hint">
          在后台直接拿题目生成建议再打分，不发到任何群，也不算进采纳统计。每道题调两次模型，{count} 道题大约 {minutes} 分钟。
        </p>
        {error && <p className="auth-error">{error}</p>}
        <div className="dialog-actions">
          <button type="button" onClick={onClose}>取消</button>
          <button type="submit" className="primary" disabled={busy || !count}>开始</button>
        </div>
      </form>
    </div>
  );
}

/** 滚动题库：后台自己补题、封顶、淘汰。这里讲清楚规则，显示每块用了多少、上次什么时候补的 */
function RollingPanel({ set, admin, onRefreshed, notify }: {
  set: EvalSet;
  admin: boolean;
  onRefreshed: () => void;
  notify: (t: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  const sch = set.schedule;
  const src = set.sources ?? {};
  const cap = EVAL_AREAS.reduce((n, a) => n + (set.caps?.[a] ?? 0), 0);

  const refresh = async () => {
    setBusy(true);
    try {
      const r = await refreshEvalSet(set.name);
      const parts = [`新增 ${r.added.length} 道`, `淘汰 ${r.retired.length} 道`];
      if (r.duplicate) parts.push(`${r.duplicate} 道和已有题重复没加`);
      if (r.pending) parts.push(`${r.pending} 道这次没处理完，下次再补`);
      notify(r.version ? `补好了，第 ${r.version} 版：${parts.join("，")}` : `没有新题可补${r.duplicate ? `（${r.duplicate} 道和已有题重复）` : ""}`);
      onRefreshed();
    } catch (e) {
      notify(`补题失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="rolling">
      <div className="rolling-head">
        <div>
          <b>滚动题库{set.version ? ` · 第 ${set.version} 版` : ""}</b>
          <p className="muted">
            {sch?.refresh_enabled !== false
              ? `每天 ${sch?.refresh_hour ?? 2}:00 从同事真实回复、客户没再追问的问答里补新题，客户只是道谢、说好了这种收尾话不算题，和已有题意思相同的不加`
              : "每天自动补题已关闭"}
            {sch?.weekly_enabled !== false && `；每${WEEKDAY[sch?.weekly_weekday ?? 0]} ${sch?.weekly_hour ?? 3}:00 自动跑一轮评测`}。
            {cap > 0 && `最多 ${cap} 道，满了先换掉连续几轮都答对的简单题和最旧的题，最近答错过的题留着。`}
          </p>
        </div>
        {admin && (
          <div className="head-actions">
            <button disabled={busy} onClick={refresh} title="不等明天凌晨，现在就补一次">
              {busy ? "补题中…" : "现在补一次"}
            </button>
          </div>
        )}
      </div>
      <div className="rolling-meters">
        {EVAL_AREAS.map((a) => {
          const n = set.areas[a] ?? 0;
          const c = set.caps?.[a] ?? 0;
          return (
            <div key={a} className="rolling-meter">
              <span className="rolling-meter-label">{AREA_LABEL[a]}</span>
              <span className="rolling-meter-value"><b>{n}</b>{c > 0 && <small> / {c} 道</small>}</span>
              {c > 0 && <div className="rolling-bar" role="meter" aria-valuemin={0} aria-valuemax={c} aria-valuenow={n} aria-label={`${AREA_LABEL[a]} ${n} / ${c} 道`}><i style={{ width: `${Math.min(100, (n / c) * 100)}%` }} /></div>}
            </div>
          );
        })}
        <div className="rolling-meter">
          <span className="rolling-meter-label">题从哪来</span>
          <span className="rolling-meter-sources">
            {!!src.seed && <span>原有题库挑的 <b>{src.seed}</b></span>}
            <span>每天自动补的 <b>{src.auto ?? 0}</b></span>
            {!!src.import && <span>导入的 <b>{src.import}</b></span>}
          </span>
          <small className="muted">{set.last_refresh_at ? `上次补题 ${when(set.last_refresh_at)}` : "还没补过题"}</small>
        </div>
      </div>
    </section>
  );
}

/** 得分趋势：这个题库每一轮完整评测（跑了全部分块的）各块答对率 */
function TrendSection({ points }: { points: EvalTrendPoint[] }) {
  const data = points.map((p) => {
    const row: Record<string, unknown> = {
      label: `${new Date(p.started_at).getMonth() + 1}/${new Date(p.started_at).getDate()}`,
      tooltipLabel: `${when(p.started_at)}${p.set_version ? ` · 第 ${p.set_version} 版` : ""}\n${p.started_by ?? ""}${p.note && p.note !== p.started_by ? ` · ${p.note}` : ""}`,
    };
    for (const s of TREND_SERIES) {
      const b = p.areas.find((x) => x.area === s.area);
      row[s.key] = b && b.done ? Math.round((b.passed / b.done) * 100) : null;
    }
    return row as { label: string; tooltipLabel: string } & Record<string, unknown>;
  });
  const series = TREND_SERIES.filter((s) => data.some((d) => typeof d[s.key] === "number"));
  const last = points[points.length - 1];
  const first = points[0];
  return (
    <section className="eval-section">
      <div className="split-title">
        <span>得分趋势 · 各块答对率</span>
        <span className="muted">
          {points.length === 1 ? "目前只跑过 1 轮完整评测，跑满两轮才看得出走势" : `${day(first.started_at)} 到 ${day(last.started_at)}，共 ${points.length} 轮完整评测`}
        </span>
      </div>
      <ul className="legend">
        {series.map((s) => (
          <li key={s.key}><i style={{ background: s.color }} />{s.label}</li>
        ))}
      </ul>
      <LineChart data={data} series={series} ariaLabel="各块答对率趋势" yMax={100} format={(v) => `${v}%`} endLabels />
      <p className="eval-hint">题库每天会换掉一些题，每一轮的题不完全相同：看大致走势；某几道题前后变好变差，点开下面那一轮看「和上一轮比」。</p>
    </section>
  );
}

/** 题库变动：每一版加了、淘汰了哪些题 */
function VersionsSection({ versions }: { versions: EvalSetVersion[] }) {
  const [open, setOpen] = useState<number | null>(null);
  const [all, setAll] = useState(false);
  const shown = all ? versions : versions.slice(0, 8);
  return (
    <section className="eval-section">
      <div className="split-title">
        <span>题库变动</span>
        <span className="muted">点一行看这一版加了、换掉了哪些题</span>
      </div>
      <div className="stats-table-wrap">
        <table className="stats-table versions-table">
          <thead>
            <tr>
              <th>版本</th>
              <th>时间</th>
              <th>谁改的</th>
              <th className="num">新增</th>
              <th className="num">淘汰</th>
              <th className="num">之后共</th>
              <th>说明</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((v) => (
              <Fragment key={v.version}>
                <tr className={`clickable ${open === v.version ? "open" : ""}`} onClick={() => !selecting() && setOpen(open === v.version ? null : v.version)}>
                  <td>第 {v.version} 版</td>
                  <td>{when(v.created_at)}</td>
                  <td>{v.by}</td>
                  <td className="num">{v.added ? <span className="ok-text">+{v.added}</span> : ""}</td>
                  <td className="num">{v.retired ? <span className="muted">−{v.retired}</span> : ""}</td>
                  <td className="num">{v.total}</td>
                  <td className="note-col">{v.note}</td>
                </tr>
                {open === v.version && (
                  <tr className="detail-row">
                    <td colSpan={7}>
                      {v.changes?.length ? (
                        <ul className="version-changes">
                          {v.changes.map((c) => (
                            <li key={`${c.action}-${c.code}`}>
                              <span className={`badge ${c.action === "added" ? "ok" : "muted"}`}>{c.action === "added" ? "新增" : "淘汰"}</span>
                              <span className="code">{c.code}</span>
                              <span className="kn-branch">{AREA_LABEL[c.area] ?? c.area}</span>
                              <span className="q-text">{c.question}</span>
                              {c.action === "retired" && c.reason && <small className="muted">{RETIRE_LABEL[c.reason] ?? c.reason}</small>}
                            </li>
                          ))}
                        </ul>
                      ) : (
                        <p className="muted pad-s">这一版没有记逐题明细</p>
                      )}
                    </td>
                  </tr>
                )}
              </Fragment>
            ))}
          </tbody>
        </table>
      </div>
      {versions.length > 8 && (
        <button className="link" onClick={() => setAll(!all)}>{all ? "收起" : `看全部 ${versions.length} 版`}</button>
      )}
    </section>
  );
}

/** 刚拖选了文字（想复制题目）时，松开鼠标不算点这一行 */
const selecting = () => !!window.getSelection()?.toString();

function ResultDetail({ r }: { r: EvalResult }) {
  const docs = (r.knowledge ?? []).filter((k) => k.kind !== "workbench" && k.kind !== "history");
  const similar = (r.knowledge ?? []).filter((k) => k.kind === "workbench" || k.kind === "history");
  return (
    <div className="eval-detail">
      <div className="eval-cols">
        <section>
          <h4>题目</h4>
          {r.context && <pre className="eval-context">{r.context}</pre>}
          <p className="eval-q">{r.question}</p>
          {!!r.data?.alt_questions?.length && (
            <p className="eval-meta">其他人的问法：{r.data.alt_questions.join(" ／ ")}</p>
          )}
          {r.expect_reply !== null ? (
            <p><b>期望：</b>{r.expect_reply ? "需要回复" : "不需要回复（寒暄、确认、致谢）"}</p>
          ) : (
            <>
              <p><b>{r.source === "auto" ? "同事当时的回复（标准答案）：" : "期望答案要点："}</b>{r.expected || "（没有单独写要点，按下面数字人当时被认可的回答判）"}</p>
              {r.must_not && <p><b>不应出现：</b>{r.must_not}</p>}
              {r.reference && <p className="eval-ref"><b>{REFERENCE_LABEL[r.kind] ?? "数字人当时的回答"}：</b>{r.reference}</p>}
              {r.data?.general_answer && <p className="eval-ref"><b>知识库里整理后的答案：</b>{r.data.general_answer}</p>}
            </>
          )}
          <p className="eval-meta">
            {[r.data?.source, r.data?.signal, r.source === "auto" && r.added_at ? `${day(r.added_at)}补进题库` : null].filter(Boolean).join(" · ")}
          </p>
          {!!r.data?.basis?.length && (
            <ul className="eval-basis">
              {r.data.basis.map((b) => {
                const m = b.match(/^《(.+)》(https?:\/\/\S+)$/);
                return <li key={b}>{m ? <a href={m[2]} target="_blank" rel="noreferrer">{m[1]}</a> : b}</li>;
              })}
            </ul>
          )}
        </section>
        <section>
          <h4>
            AI 这次的建议
            {r.done && !r.error && (
              <small>
                {r.can_answer ? "有把握直接回复" : "没把握"}
                {r.needs_reply === false && " · 判断不用回复"}
                {r.seconds ? ` · ${r.seconds} 秒` : ""}
              </small>
            )}
          </h4>
          {!r.done ? (
            <p className="muted">还没跑到这道题</p>
          ) : r.error ? (
            <p className="error">{r.error}</p>
          ) : (
            <>
              {r.understood_question && r.understood_question.trim() !== r.question.trim() && (
                <p className="ai-question">
                  <b>AI 理解的问题</b>
                  <span>{r.understood_question}</span>
                </p>
              )}
              <p className="eval-reply">{r.reply}</p>
              {r.verdict_reason && (
                <p className={`eval-why ${r.passed ? "ok" : ""}`}><b>判分：{r.verdict ?? "没打分"}。</b>{r.verdict_reason}</p>
              )}
              <h5>
                查到的知识
                {r.has_expected_docs && (
                  <small className={r.retrieval_rank ? "ok-text" : "warn-text"}>
                    {r.retrieval_rank ? `依据文档排第 ${r.retrieval_rank} 条` : "没查到依据文档"}
                  </small>
                )}
              </h5>
              {r.knowledge_error && <p className="kn-error">{r.knowledge_error}</p>}
              {docs.length + similar.length === 0 ? (
                <p className="muted">没有查到参考知识</p>
              ) : (
                <ul className="eval-kn">
                  {[...docs, ...similar].map((k) => (
                    <li key={`${k.kind}-${k.source_id}`} className={k.cited ? "cited" : ""}>
                      <span className={`kn-kind ${k.kind === "card" || k.kind === "workbench" ? "verified" : ""}`}>{KNOWLEDGE_KIND[k.kind] ?? k.kind}</span>
                      <span className="kn-branch">{k.branch}</span>
                      {k.url ? <a href={k.url} target="_blank" rel="noreferrer">{k.title}</a> : <span className="kn-title">{k.title}</span>}
                      {k.cited && <small>引用了</small>}
                    </li>
                  ))}
                </ul>
              )}
            </>
          )}
        </section>
      </div>
    </div>
  );
}

/** 回复建议评测：一键拿题库跑一遍生成建议的流程，按「有数 + 知数」「数据中台」分开看答对多少，和上一轮比。 */
export default function EvalPage({ me, notify }: { me: Staff; notify: (t: string) => void }) {
  const admin = me.role === "admin";
  const [sets, setSets] = useState<EvalSet[] | null>(null);
  const [setName, setSetName] = useState<string>("");
  const [runs, setRuns] = useState<EvalRun[]>([]);
  const [runId, setRunId] = useState<string | null>(null);
  const [run, setRun] = useState<EvalRunDetail | null>(null);
  const [results, setResults] = useState<EvalResult[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [starting, setStarting] = useState(false);
  const [open, setOpen] = useState<string | null>(null);
  const [areaFilter, setAreaFilter] = useState<EvalArea | "all">("all");
  const [kindFilter, setKindFilter] = useState("");
  const [onlyFailed, setOnlyFailed] = useState(false);
  const [onlyChanged, setOnlyChanged] = useState(false);
  const [query, setQuery] = useState("");
  const [versions, setVersions] = useState<EvalSetVersion[]>([]);
  const [trend, setTrend] = useState<EvalTrendPoint[]>([]);
  const fileInput = useRef<HTMLInputElement>(null);

  const loadSets = useCallback(() => {
    fetchEvalSets()
      .then((s) => {
        setSets(s);
        // 默认看后台自动维护的滚动题库
        setSetName((cur) => cur || s.find((x) => x.rolling)?.name || s[s.length - 1]?.name || "");
      })
      .catch((e: Error) => setError(e.message));
  }, []);

  // 没手动点过历次评测时，一直看最新的一轮（别人新开了一轮也跟过去）
  const followLatest = useRef(true);
  const loadRuns = useCallback(() => {
    fetchEvalRuns()
      .then((rs) => {
        setRuns(rs);
        setRunId((cur) => (followLatest.current ? rs[0]?.id ?? null : cur));
      })
      .catch((e: Error) => setError(e.message));
  }, []);

  useEffect(() => {
    loadSets();
    loadRuns();
    const t = setInterval(loadRuns, 20_000);
    return () => clearInterval(t);
  }, [loadSets, loadRuns]);

  // 选中的这一轮：进行中时每 5 秒刷新进度，每 20 秒刷新逐题结果
  useEffect(() => {
    if (!runId) {
      setRun(null);
      setResults([]);
      return;
    }
    let stop = false;
    let tick = 0;
    const load = (withResults: boolean) => {
      fetchEvalRun(runId)
        .then((d) => {
          if (stop) return;
          setRun(d);
          if (!active(d)) loadRuns();
        })
        .catch((e: Error) => setError(e.message));
      if (withResults)
        fetchEvalResults(runId)
          .then((rs) => !stop && setResults(rs))
          .catch((e: Error) => setError(e.message));
    };
    load(true);
    const t = setInterval(() => {
      tick += 1;
      setRun((cur) => {
        if (active(cur)) load(tick % 4 === 0);
        return cur;
      });
    }, 5000);
    return () => {
      stop = true;
      clearInterval(t);
    };
  }, [runId, loadRuns]);

  // 跑完的那一刻再取一次逐题结果
  const finished = run && !active(run);
  useEffect(() => {
    if (finished && runId) fetchEvalResults(runId).then(setResults).catch(() => {});
  }, [finished, runId]);

  // 选中题库的变动记录和得分趋势；有一轮跑完（runs 变了）时一起刷新
  const finishedRuns = runs.filter((r) => !active(r)).length;
  useEffect(() => {
    if (!setName) return;
    let stop = false;
    fetchEvalVersions(setName).then((v) => !stop && setVersions(v)).catch(() => !stop && setVersions([]));
    fetchEvalTrend(setName).then((t) => !stop && setTrend(t)).catch(() => !stop && setTrend([]));
    return () => {
      stop = true;
    };
  }, [setName, finishedRuns, sets]);

  // 换了题库：下面显示这个题库最近的一轮
  const shownFor = useRef("");
  useEffect(() => {
    if (!setName || !runs.length || shownFor.current === setName) return;
    shownFor.current = setName;
    const latest = runs.find((r) => r.set_name === setName);
    if (latest && latest.id !== runId) {
      followLatest.current = latest.id === runs[0].id;
      setRunId(latest.id);
      setOpen(null);
    }
  }, [setName, runs, runId]);

  const set = sets?.find((s) => s.name === setName);
  const running = runs.find(active);
  const prev = run?.previous;

  const kinds = useMemo(() => Array.from(new Set(results.map((r) => r.kind))), [results]);
  const shown = useMemo(() => {
    const q = query.trim();
    return results.filter(
      (r) =>
        (areaFilter === "all" || r.area === areaFilter) &&
        (!kindFilter || r.kind === kindFilter) &&
        (!onlyFailed || (r.done && !r.passed)) &&
        (!onlyChanged || (r.done && r.previous_passed !== null && r.previous_passed !== r.passed)) &&
        (!q || r.question.includes(q) || r.code.includes(q)),
    );
  }, [results, areaFilter, kindFilter, onlyFailed, onlyChanged, query]);

  const onImport = async (file: File) => {
    const name = (setName || "v1").trim();
    try {
      const r = await importEvalSet(name, file);
      notify(
        `题库 ${r.name}：新增 ${r.added} 道，更新 ${r.updated} 道${r.retired ? `，停用 ${r.retired} 道` : ""}` +
          (r.reviewing ? `；${r.reviewing} 道待复核，暂不算分` : ""),
      );
      setSetName(r.name);
      loadSets();
    } catch (e) {
      notify(`导入失败：${(e as Error).message}`);
    }
  };

  const onStop = async () => {
    if (!run) return;
    try {
      setRun({ ...run, ...(await stopEval(run.id)) });
      notify("手上这几道题跑完就停");
    } catch (e) {
      notify(`停止失败：${(e as Error).message}`);
    }
  };

  if (error && !sets) return <div className="page-panel"><p className="error pad">加载失败：{error}</p></div>;
  if (!sets) return <div className="page-panel"><p className="empty pad">加载中…</p></div>;

  // 这一轮还没跑到这块时不显示 0%
  const sub = (b: EvalBucket | undefined, text: (b: EvalBucket) => string) =>
    !b ? "这一轮没跑这块" : b.done ? text(b) : "还没跑到";
  const bi = bucket(run?.summary, "BI+知数");
  const ed = bucket(run?.summary, "数据中台");
  const general = bucket(run?.summary, "通用");
  const dBi = delta(bi, bucket(prev?.summary, "BI+知数"));
  // v1 的「通用」只有是否需要回复的判断题；滚动题库里还有通用的问答题
  const judgeOnly = !!run && run.kinds.filter((k) => k.area === "通用").every((k) => k.kind === "是否需要回复");

  return (
    <div className="page-panel stats eval">
      <div className="eval-head">
        <div className="eval-set">
          <span className="muted">题库</span>
          {sets.length ? (
            <select value={setName} onChange={(e) => setSetName(e.target.value)}>
              {sets.map((s) => <option key={s.name} value={s.name}>{s.name}{s.rolling ? "（自动更新）" : ""} · {s.total} 道{s.version ? ` · 第 ${s.version} 版` : ""}</option>)}
            </select>
          ) : (
            <b>还没有题目</b>
          )}
          {set && !set.rolling && (
            <small className="muted">
              {EVAL_AREAS.filter((a) => set.areas[a]).map((a) => `${AREA_LABEL[a]} ${set.areas[a]}`).join(" · ")}
              {set.reviewing > 0 && ` · 另有 ${set.reviewing} 道待复核，暂不算分`}
            </small>
          )}
        </div>
        {admin && (
          <div className="head-actions">
            <input ref={fileInput} type="file" accept=".jsonl,.json" hidden onChange={(e) => {
              const f = e.target.files?.[0];
              e.target.value = "";
              if (f) onImport(f);
            }} />
            <button onClick={() => fileInput.current?.click()} title={`导入到题库「${setName || "v1"}」：同编号的题覆盖，文件里没有了的题停用`}>导入题目</button>
            <button className="primary" disabled={!set || !!running} title={running ? "已经有一轮在跑" : ""} onClick={() => setStarting(true)}>
              开始评测
            </button>
          </div>
        )}
      </div>

      {set?.rolling && <RollingPanel set={set} admin={admin} onRefreshed={loadSets} notify={notify} />}
      {trend.length > 0 && <TrendSection points={trend} />}

      {!sets.length && (
        <p className="empty pad">
          {admin ? "点右上角「导入题目」，选评测集文件（.jsonl），再开始评测。" : "管理员还没导入题目。"}
        </p>
      )}

      {run && active(run) && (
        <div className="eval-progress">
          <div>
            <b>{run.status === "stopping" ? "正在停止" : "正在跑"}</b>　{run.done} / {run.total} 道
            <small className="muted">　{when(run.started_at)} {run.started_by} 发起，不发到任何群</small>
          </div>
          <div className="eval-bar"><i style={{ width: `${run.total ? (run.done / run.total) * 100 : 0}%` }} /></div>
          {admin && run.status === "running" && <button className="link" onClick={onStop}>停止</button>}
        </div>
      )}

      {run && (
        <>
          <div className="tiles">
            <Tile
              label="有数 + 知数 · 答对"
              value={bi ? pct(bi.passed, bi.done) : "—"}
              sub={sub(bi, (b) => `${b.done} 道里答对 ${b.passed} 道${dBi === null ? "" : dBi === 0 ? "，和上一轮持平" : `，比上一轮${dBi > 0 ? "高" : "低"} ${Math.abs(dBi)} 个百分点`}`)}
            />
            <Tile
              label="有数 + 知数 · 查到依据"
              value={bi ? pct(bi.retrieval_hit, bi.retrieval_total) : "—"}
              sub={sub(bi, (b) => `${b.retrieval_total} 道有依据文档的题，查到 ${b.retrieval_hit} 道`)}
            />
            <Tile
              label="数据中台 · 答对"
              value={ed ? pct(ed.passed, ed.done) : "—"}
              sub={sub(ed, (b) => `${b.done} 道里答对 ${b.passed} 道；和有数、知数分开算`)}
              tone="aside"
            />
            <Tile
              label={judgeOnly ? "是否需要回复 · 判断对" : "通用 · 答对"}
              value={general ? pct(general.passed, general.done) : "—"}
              sub={sub(general, (b) => `${b.done} 道里${judgeOnly ? "判断" : "答"}对 ${b.passed} 道${judgeOnly ? "" : "（含是否需要回复的判断题）"}`)}
            />
          </div>

          <section className="eval-section">
            <div className="split-title">
              <span>
                {when(run.started_at)} · {run.started_by} · {STATUS_LABEL[run.status]}
                {run.set_version ? ` · ${run.set_name} 第 ${run.set_version} 版` : ""}
                {run.model && ` · 模型 ${run.model}`}
                {run.note && ` · ${run.note}`}
              </span>
              {prev && (
                <span className="muted">
                  对比上一轮（{when(prev.started_at)}）：变好 <b className="ok-text">{prev.better}</b> 道，变差 <b className="warn-text">{prev.worse}</b> 道
                </span>
              )}
            </div>
            <div className="stats-table-wrap">
              <table className="stats-table">
                <thead>
                  <tr>
                    <th>分块</th>
                    <th>题型</th>
                    <th className="num">已跑</th>
                    <th className="num">对</th>
                    <th className="num">部分对</th>
                    <th className="num">错</th>
                    <th className="num">没答上</th>
                    <th className="num" title="建议没生成出来，或打分没成功">出错</th>
                    <th className="num">答对率</th>
                    <th className="num" title="题目带依据文档时，工作台检索有没有查到">查到依据</th>
                  </tr>
                </thead>
                <tbody>
                  {run.kinds.map((b, i) => {
                    const first = i === 0 || run.kinds[i - 1].area !== b.area;
                    const v = b.verdicts;
                    return (
                      <tr key={`${b.area}-${b.kind}`} className={first && i ? "area-start" : ""}>
                        <td>{first ? AREA_LABEL[b.area] : ""}</td>
                        <td>{b.kind}</td>
                        <td className="num">{b.done === b.total ? b.total : `${b.done}/${b.total}`}</td>
                        <td className="num">{(v["对"] ?? 0) + (v["判断对"] ?? 0) || ""}</td>
                        <td className="num">{v["部分对"] || ""}</td>
                        <td className="num">{(v["错"] ?? 0) + (v["判断错"] ?? 0) || ""}</td>
                        <td className="num">{v["没答上"] || ""}</td>
                        <td className="num">{b.errors + b.unjudged || ""}</td>
                        <td className="num"><b>{pct(b.passed, b.done)}</b></td>
                        <td className="num">{b.retrieval_total ? `${b.retrieval_hit}/${b.retrieval_total}` : ""}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>

          <section className="eval-section">
            <div className="eval-filters">
              <div className="subtabs">
                {(["all", ...EVAL_AREAS] as const).map((a) => (
                  <button key={a} className={areaFilter === a ? "on" : ""} onClick={() => setAreaFilter(a)}>
                    {a === "all" ? "全部" : AREA_LABEL[a]}
                  </button>
                ))}
              </div>
              <select value={kindFilter} onChange={(e) => setKindFilter(e.target.value)}>
                <option value="">全部题型</option>
                {kinds.map((k) => <option key={k} value={k}>{k}</option>)}
              </select>
              <label className="check"><input type="checkbox" checked={onlyFailed} onChange={(e) => setOnlyFailed(e.target.checked)} />只看没通过</label>
              {prev && (
                <label className="check"><input type="checkbox" checked={onlyChanged} onChange={(e) => setOnlyChanged(e.target.checked)} />只看和上一轮不同</label>
              )}
              <input className="eval-search" placeholder="搜问题或编号" value={query} onChange={(e) => setQuery(e.target.value)} />
              <small className="muted">{shown.length} 道</small>
            </div>
            <div className="stats-table-wrap">
              <table className="stats-table eval-table">
                <thead>
                  <tr>
                    <th>编号</th>
                    <th>题型</th>
                    <th className="q-col">问题</th>
                    <th>这一轮</th>
                    {prev && <th>上一轮</th>}
                    <th>查到依据</th>
                  </tr>
                </thead>
                <tbody>
                  {shown.map((r) => (
                    <Fragment key={r.case_id}>
                      <tr className={`clickable ${open === r.case_id ? "open" : ""}`} onClick={() => !selecting() && setOpen(open === r.case_id ? null : r.case_id)}>
                        <td className="code">{r.code}</td>
                        <td className="kind-col">
                          {r.kind}
                          {r.source === "auto" && <span className="badge send" title={r.added_at ? `${when(r.added_at)} 从群里真实问答自动补进来的` : "从群里真实问答自动补进来的"}>新题</span>}
                        </td>
                        <td className="q-col"><span className="q-text">{r.question}</span></td>
                        <td><VerdictBadge r={r} /></td>
                        {prev && (
                          <td>
                            {r.previous_passed === null ? "" : r.previous_passed ? <span className="ok-text">通过</span> : <span className="muted">没通过</span>}
                          </td>
                        )}
                        <td>{!r.has_expected_docs || !r.done || r.error ? "" : r.retrieval_rank ? `第 ${r.retrieval_rank} 条` : <span className="warn-text">没查到</span>}</td>
                      </tr>
                      {open === r.case_id && (
                        <tr className="detail-row">
                          <td colSpan={prev ? 6 : 5}><ResultDetail r={r} /></td>
                        </tr>
                      )}
                    </Fragment>
                  ))}
                  {!shown.length && (
                    <tr><td colSpan={prev ? 6 : 5} className="empty">没有符合条件的题</td></tr>
                  )}
                </tbody>
              </table>
            </div>
          </section>
        </>
      )}

      {sets.length > 0 && !run && (
        <p className="empty pad">{admin ? "还没跑过评测，点右上角「开始评测」。" : "还没跑过评测。"}</p>
      )}

      {versions.length > 0 && <VersionsSection versions={versions} />}

      {runs.length > 1 && (
        <section className="eval-section">
          <div className="split-title"><span>历次评测</span></div>
          <div className="stats-table-wrap">
            <table className="stats-table">
              <thead>
                <tr>
                  <th>开始时间</th>
                  <th>发起人</th>
                  <th>题库</th>
                  <th>版本</th>
                  <th>范围</th>
                  <th>状态</th>
                  <th className="num">有数 + 知数</th>
                  <th className="num">数据中台</th>
                  <th className="num">通用</th>
                  <th>模型</th>
                  <th>说明</th>
                </tr>
              </thead>
              <tbody>
                {runs.map((r) => {
                  const cell = (a: EvalArea) => {
                    const b = bucket(r.summary, a);
                    return b && b.done ? pct(b.passed, b.done) : "";
                  };
                  return (
                    <tr key={r.id} className={`clickable ${r.id === runId ? "open" : ""}`} onClick={() => { followLatest.current = r.id === runs[0]?.id; setRunId(r.id); setOpen(null); }}>
                      <td>{when(r.started_at)}</td>
                      <td>{r.started_by}</td>
                      <td>{r.set_name}</td>
                      <td>{r.set_version ? `第 ${r.set_version} 版` : ""}</td>
                      <td>{r.areas ? r.areas.map((a) => AREA_LABEL[a]).join("、") : "全部"}</td>
                      <td>{STATUS_LABEL[r.status]}{active(r) ? ` ${r.done}/${r.total}` : ""}</td>
                      <td className="num">{cell("BI+知数")}</td>
                      <td className="num">{cell("数据中台")}</td>
                      <td className="num">{cell("通用")}</td>
                      <td>{r.model}</td>
                      <td className="note-col">{r.note}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </section>
      )}

      {starting && set && (
        <StartDialog
          set={set}
          onClose={() => setStarting(false)}
          onStarted={(r) => {
            setStarting(false);
            setRuns((rs) => [r, ...rs]);
            followLatest.current = true;
            setRunId(r.id);
            setOpen(null);
            notify("开始跑了，可以先去忙别的，跑完这里会更新");
          }}
        />
      )}
    </div>
  );
}
