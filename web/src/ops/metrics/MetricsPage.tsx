import { useEffect, useMemo, useState, type ReactNode } from "react";
import { CHANNEL_LABEL, UNUSED_REASON_LABEL, type Channel } from "../../api";
import { fetchBlindSummary, sampleBlind, type BlindSummary } from "../../blind/api";
import { addDays, beijingDate } from "../data";
import LineChart, { type Series } from "../LineChart";
import { fetchMetrics, type BreakdownRow, type Kpi, type Metrics, type MetricsQuery } from "./api";
import { change, clock, dur, md, n, pct, PERIODS, periodRange, slash, weekday, type Period } from "./format";
import "./metrics.css";

function Select<T extends string>({ label, value, onChange, options }: { label: string; value: T; onChange: (v: T) => void; options: [T, string][] }) {
  return (
    <label className="ops-field">
      <span>{label}</span>
      <select value={value} onChange={(e) => onChange(e.target.value as T)}>
        {options.map(([v, l]) => (
          <option key={v} value={v}>{l}</option>
        ))}
      </select>
    </label>
  );
}

function Card({ title, sub, right, children, className = "" }: { title: string; sub?: ReactNode; right?: ReactNode; children: ReactNode; className?: string }) {
  return (
    <section className={`ops-card ${className}`}>
      <div className="ops-card-head">
        <div>
          <h3>{title}</h3>
          {sub && <p>{sub}</p>}
        </div>
        {right}
      </div>
      {children}
    </section>
  );
}

/** 头部指标卡：本期数字 + 和上期比 */
function Tile({ label, value, sub, kpi, kind, lowerBetter, neutral, hero, hint }: {
  label: string; value: string; sub?: ReactNode; kpi: Kpi; kind: "count" | "rate" | "time"; lowerBetter?: boolean; neutral?: boolean; hero?: boolean; hint?: string;
}) {
  const c = change(kpi.value, kpi.prev, kind, lowerBetter);
  if (c && neutral) c.tone = "";
  return (
    <div className={`tile ops-tile mx-tile ${hero ? "hero" : ""}`} title={hint}>
      <span className="tile-label">{label}</span>
      <b className="tile-value">{value}</b>
      <span className="tile-sub">{c ? <span className={c.tone}>{c.text}</span> : <span>上期没有数据</span>}</span>
      {sub && <span className="tile-sub mx-tile-more">{sub}</span>}
    </div>
  );
}

/** 横条：一类一个条，长度按最大值比例；有上期数字时在右边写出来 */
function Bars({ rows, unit = "", format }: { rows: { label: string; value: number; prev?: number; note?: string }[]; unit?: string; format?: (v: number) => string }) {
  const max = Math.max(1, ...rows.map((r) => r.value));
  const f = format ?? n;
  if (!rows.length) return <p className="empty">这段时间没有数据</p>;
  return (
    <ul className="mx-bars">
      {rows.map((r) => (
        <li key={r.label}>
          <span className="mx-bar-label" title={r.label}>{r.label}</span>
          <span className="mx-bar-track" title={`${r.label}：${f(r.value)}${unit}${r.prev !== undefined ? `，上期 ${f(r.prev)}${unit}` : ""}`}><i style={{ width: `${(r.value / max) * 100}%` }} /></span>
          <b className="mx-bar-value">{f(r.value)}{unit && <small>{unit}</small>}</b>
          <span className="mx-bar-prev">{r.note ?? (r.prev !== undefined ? `上期 ${f(r.prev)}` : "")}</span>
        </li>
      ))}
    </ul>
  );
}

const PARTS = [["exact", "原样采纳"], ["minor", "小改"], ["major", "大改"], ["unused", "没用 AI 建议"]] as const;

function AdoptionSplit({ ai }: { ai: Metrics["ai"] }) {
  const total = ai.exact + ai.minor + ai.major + ai.unused;
  if (!total) return <div className="split tall empty" />;
  return (
    <>
      <div className="split tall" role="img" aria-label={PARTS.map(([k, l]) => `${l} ${ai[k]} 条`).join("，")}>
        {PARTS.filter(([k]) => ai[k] > 0).map(([k, l]) => (
          <span key={k} className={`seg ${k}`} style={{ flexGrow: ai[k] }} title={`${l} ${ai[k]} 条（${pct(ai[k] / total)}）`}>
            {ai[k] / total >= 0.12 && pct(ai[k] / total)}
          </span>
        ))}
      </div>
      <ul className="legend">
        {PARTS.map(([k, l]) => (
          <li key={k}><i className={`seg ${k}`} />{l} <b>{ai[k]}</b></li>
        ))}
      </ul>
    </>
  );
}

/** 按天的数字；超过 62 天按周合起来，不然横轴太挤 */
function series(daily: Metrics["daily"]) {
  if (daily.length <= 62) return daily.map((d) => ({ key: d.date, label: md(d.date), tooltipLabel: `${slash(d.date)} ${weekday(d.date)}`, rows: [d] }));
  const weeks: { key: string; label: string; tooltipLabel: string; rows: Metrics["daily"] }[] = [];
  for (const d of daily) {
    const day = new Date(d.date + "T00:00:00Z").getUTCDay();
    const monday = addDays(d.date, -((day + 6) % 7));
    const last = weeks[weeks.length - 1];
    if (last && last.key === monday) last.rows.push(d);
    else weeks.push({ key: monday, label: md(monday), tooltipLabel: `${slash(monday)} 那一周`, rows: [d] });
  }
  return weeks;
}

const VOLUME: Series[] = [
  { key: "conversations", label: "会话", color: "var(--ops-1)" },
  { key: "rounds", label: "客户提问", color: "var(--ops-3)" },
];
const RATES: Series[] = [
  { key: "adoption", label: "采纳率", color: "var(--ops-1)" },
  { key: "workbench", label: "工作台使用率", color: "var(--ops-3)" },
];

const sum = (rows: Metrics["daily"], k: "conversations" | "rounds" | "replied" | "workbench" | "adopted" | "exact" | "overdue" | "answers") =>
  rows.reduce((a, r) => a + (r[k] ?? 0), 0);

// 收到、好的和「稍等，我看下」都算先接住，合成一行看
const KIND_ROWS = [["answer", "正式答复", ["answer"]], ["ack", "先接住（收到、稍等，我看下）", ["ack", "hold"]], ["ask", "追问信息", ["ask"]]] as const;
const kindCount = (o: Partial<Record<string, number>>, keys: readonly string[]) => keys.reduce((a, k) => a + (o[k] ?? 0), 0);

/** 我们发出去的话是哪一类：只有正式答复才拿来和 AI 建议比 */
function ReplyKinds({ ai }: { ai: Metrics["ai"] }) {
  const wb = ai.reply_kinds;
  const direct = ai.direct_kinds;
  if (!wb) return <p className="empty">新口径上线后才有这项数据</p>;
  return (
    <>
      <div className="mx-sub-title">工作台发出的</div>
      <Bars rows={KIND_ROWS.map(([, l, ks]) => ({ label: l, value: kindCount(wb, ks) }))} unit=" 条" />
      {direct && (
        <>
          <div className="mx-sub-title">直接在群里说的</div>
          <Bars rows={KIND_ROWS.map(([, l, ks]) => ({ label: l, value: kindCount(direct, ks) }))} unit=" 条" />
        </>
      )}
    </>
  );
}

/** 没用 AI 建议的正式答复：同事点的原因 */
function UnusedReasons({ reasons }: { reasons?: Partial<Record<string, number>> }) {
  if (!reasons) return <p className="empty">新口径上线后才有这项数据</p>;
  const rows = Object.entries(reasons)
    .filter(([k, v]) => k !== "none" && v)
    .map(([k, v]) => ({ label: UNUSED_REASON_LABEL[k as keyof typeof UNUSED_REASON_LABEL] ?? k, value: v ?? 0 }))
    .sort((a, b) => b.value - a.value);
  const none = reasons.none ?? 0;
  return (
    <>
      {rows.length ? <Bars rows={rows} unit=" 条" /> : <p className="empty">还没有人点原因</p>}
      {none > 0 && <p className="ops-foot">另有 {n(none)} 条没选原因（选填）。</p>}
    </>
  );
}

function ProductTable({ rows }: { rows: NonNullable<Metrics["products"]> }) {
  return (
    <div className="stats-table-wrap">
      <table className="stats-table">
        <thead>
          <tr>
            <th>产品线</th>
            <th className="num">客户提问</th>
            <th className="num" title="没经过工作台、直接在群里回的">群里直接回</th>
            <th className="num">工作台发出</th>
            <th className="num" title="AI 写好了建议、我们发的是正式答复的提问">正式答复</th>
            <th className="num" title="正式答复里用了 AI 建议的比例（原样、小改、删减着用、意思一样）">采纳率</th>
            <th className="num" title="这条产品线需要回复的提问里，AI 写好了建议、正式答复没用上（或转同事、转工单）的比例">没答上</th>
            <th className="num" title="正式答复发出时 AI 还没写好，不算没答上">AI 没赶上（条）</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.key}>
              <td>{r.label}</td>
              <td className="num">{n(r.rounds)}</td>
              <td className="num">{n(r.direct)}</td>
              <td className="num">{n(r.workbench)}</td>
              <td className="num">{n(r.answers)}</td>
              <td className="num">{pct(r.adoption_rate)}</td>
              <td className={`num ${r.missed_rate !== null && r.missed_rate >= 0.3 ? "mx-warn" : ""}`}>{pct(r.missed_rate)}</td>
              <td className="num">{r.late || "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** AI 没答上最多的群：先请群负责人在客户档案卡里写「团队补充」，AI 生成建议时会带上 */
function MissedGroups({ rows, onOpenChat }: { rows: NonNullable<Metrics["missed_groups"]>; onOpenChat?: (c: Channel, g: string) => void }) {
  if (!rows.length) return <p className="empty">这段时间没有 AI 没答上的提问</p>;
  return (
    <div className="stats-table-wrap">
      <table className="stats-table">
        <thead>
          <tr>
            <th>群</th>
            <th className="num">没答上</th>
            <th className="num">提问</th>
            <th title="对应客户档案里写了几条「团队补充」">团队补充</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((g) => (
            <tr key={g.channel + g.group_id}>
              <td className="mx-ellipsis" title={g.group_name}>
                {onOpenChat ? (
                  <button className="ops-entity" title="打开这个群，在右侧客户档案卡里写团队补充" onClick={() => onOpenChat(g.channel, g.group_id)}>
                    {g.group_name}
                  </button>
                ) : (
                  g.group_name
                )}
                <small className="ops-minor"> {CHANNEL_LABEL[g.channel]}{g.customer ? ` · ${g.customer}` : ""}</small>
              </td>
              <td className="num mx-warn">{n(g.missed)}</td>
              <td className="num">{n(g.rounds)}</td>
              <td className={g.notes ? "" : "mx-warn"}>{g.notes === null ? "没对上客户" : g.notes ? `${g.notes} 条` : "还没写"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** 这一批（周一）抽的是前一周一到周日的提问 */
const weekSpan = (monday: string) => {
  const d = new Date(`${monday}T00:00:00`);
  const md = (x: Date) => `${x.getMonth() + 1}/${x.getDate()}`;
  const from = new Date(d);
  from.setDate(d.getDate() - 7);
  const to = new Date(d);
  to.setDate(d.getDate() - 1);
  return `${md(from)}–${md(to)}`;
};

/** 每周盲评：不是原处理人的同事判断 AI 写得对不对，看「AI 真不会」占多少 */
function BlindCard() {
  const [data, setData] = useState<BlindSummary | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const load = () =>
    fetchBlindSummary(8)
      .then((d) => {
        setData(d);
        setError(null);
      })
      .catch((e: Error) => setError(e.message));
  useEffect(() => {
    load();
  }, []);
  const sample = () => {
    setBusy(true);
    sampleBlind()
      .then((r) => {
        if (!r.count) setError("这周没有能抽的提问，或者已经抽过了");
        return load();
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setBusy(false));
  };
  const weeks = data?.weeks ?? [];
  // 这周一那批还没有（周一 9 点前、或后台没跑）才给补抽
  const thisMonday = (() => {
    const d = new Date();
    d.setDate(d.getDate() - ((d.getDay() + 6) % 7));
    return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  })();
  const missing = !!data && !error && weeks[0]?.week !== thisMonday;
  return (
    <Card
      title="AI 真不会的占多少（每周盲评）"
      sub="每周一从上周 AI 写了建议、我们也答复过的提问里抽 50 条，分给不是原处理人的同事，只看客户问的和 AI 写的，判断能不能发"
      right={
        missing && (
          <button className="link" disabled={busy} title="后台每周一 9 点自动抽；这周一的那批还没有时，点这里现在抽" onClick={sample}>
            现在抽这周的 50 条
          </button>
        )
      }
    >
      {error && <p className="error">{error}</p>}
      {!error && !weeks.length && <p className="empty">还没有盲评结果，每周一 9 点自动抽</p>}
      {weeks.length > 0 && (
        <div className="stats-table-wrap">
          <table className="stats-table">
            <thead>
              <tr>
                <th>批次</th>
                <th className="num">评了</th>
                <th className="num">能直接发</th>
                <th className="num">改几个字</th>
                <th className="num">缺内容</th>
                <th className="num">答错了</th>
                <th className="num" title="评的人信息不够、判断不了，不算进「AI 真不会」">判断不了</th>
                <th className="num" title="(缺内容 + 答错了) ÷ (评了的 − 看不出来)">AI 真不会</th>
                <th className="num" title="同一批提问里，同事实际用了 AI 建议的比例">实际采纳</th>
              </tr>
            </thead>
            <tbody>
              {weeks.map((w) => (
                <tr key={w.week}>
                  <td title={`${weekSpan(w.week)} 的提问`}>{slash(w.week)} 那批</td>
                  <td className="num">{n(w.judged)} / {n(w.total)}</td>
                  <td className="num">{n(w.send)}</td>
                  <td className="num">{n(w.tweak)}</td>
                  <td className="num">{n(w.partial)}</td>
                  <td className="num">{n(w.wrong)}</td>
                  <td className="num">{n(w.unsure)}</td>
                  <td className="num"><b>{pct(w.ai_cannot_rate)}</b></td>
                  <td className="num">{pct(w.adopted_rate ?? null)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {data?.products && data.products.length > 0 && (
        <p className="ops-foot">
          最近一周按产品线：{data.products.map((p) => `${p.label} ${pct(p.ai_cannot_rate)}（评了 ${p.judged}）`).join("，")}
        </p>
      )}
    </Card>
  );
}

function PeopleTable({ rows, label }: { rows: BreakdownRow[]; label: string }) {
  if (!rows.length) return <p className="empty">这段时间没有数据</p>;
  return (
    <div className="stats-table-wrap">
      <table className="stats-table">
        <thead>
          <tr>
            <th>{label}</th>
            <th className="num">会话</th>
            <th className="num">客户提问</th>
            <th className="num" title="已经回了客户的提问（工作台发出或直接在群里回的）">已回复</th>
            <th className="num" title="经工作台发出的回复">工作台发出</th>
            <th className="num" title="AI 写好了建议、发的是正式答复的条数（接住、稍等、追问不算）">正式答复</th>
            <th className="num" title="正式答复里用了 AI 建议的比例：原样、小改、删减着用、意思一样">采纳率</th>
            <th className="num" title="按工作时间（工作日 9:00–18:30）算">首次响应</th>
            <th className="num" title="按工作时间算，P90：九成会话在这个时间内">首次响应 P90</th>
            <th className="num" title="从客户开口到会话结束，按工作时间算">解决时长</th>
            <th className="num" title="工作时间里超时才回或没回的提问">超时漏回</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.key}>
              <td>{r.label}{r.team && <small className="ops-minor"> {r.team}</small>}</td>
              <td className="num">{n(r.conversations)}</td>
              <td className="num">{n(r.rounds)}</td>
              <td className="num">{n(r.replied)}</td>
              <td className="num">{n(r.workbench)}</td>
              <td className="num">{r.answers === undefined ? "—" : n(r.answers)}</td>
              <td className="num">{r.answers === undefined ? (r.workbench ? pct(r.adopted / r.workbench) : "—") : r.answers ? pct(r.adopted / r.answers) : "—"}</td>
              <td className="num">{dur(r.first_response_median)}</td>
              <td className="num">{dur(r.first_response_p90)}</td>
              <td className="num">{dur(r.resolve_median)}</td>
              <td className={`num ${r.overdue ? "mx-warn" : ""}`}>{r.overdue || "—"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Dashboard({ m, overdueMinutes, onOpenChat }: { m: Metrics; overdueMinutes: number; onOpenChat?: (c: Channel, g: string) => void }) {
  const k = m.kpis;
  const points = useMemo(() => series(m.daily), [m.daily]);
  const volume = points.map((p) => ({ label: p.label, tooltipLabel: p.tooltipLabel, conversations: sum(p.rows, "conversations"), rounds: sum(p.rows, "rounds") }));
  const rates = points.map((p) => {
    const wb = sum(p.rows, "workbench");
    const replied = sum(p.rows, "replied");
    // 新口径的分母是正式答复；老数据没有这一项时仍按工作台发出算
    const base = p.rows.some((r) => r.answers !== undefined) ? sum(p.rows, "answers") : wb;
    return { label: p.label, tooltipLabel: p.tooltipLabel, adoption: base ? Math.round((sum(p.rows, "adopted") / base) * 100) : null, workbench: replied ? Math.round((wb / replied) * 100) : null };
  });
  const ai = m.ai;
  const r = m.response;
  const toCustomer = (c: string) => {
    location.hash = `#issues/${encodeURIComponent(c)}`;
  };

  return (
    <>
      <div className="tiles mx-tiles">
        <Tile hero label="承接会话" value={n(k.conversations.value)} kpi={k.conversations} kind="count" neutral
          sub={<>{n(k.groups.value)} 个群 · {n(k.customers.value)} 家客户</>} hint="客户开口或我方发起、在工作台里开的会话" />
        <Tile label="客户提问" value={n(k.rounds.value)} kpi={k.rounds} kind="count" neutral
          sub={<>工作台使用率 {pct(k.workbench_reply_rate.value)}</>} hint="需要回复的提问轮次（一轮里连着发的几条算一次）。工作台使用率：已回复的里面经工作台发出的比例，直接在群里回的不算" />
        <Tile label="AI 建议采纳率" value={pct(k.adoption_rate.value)} kpi={k.adoption_rate} kind="rate"
          sub={<>原样采纳 {pct(k.exact_rate.value)}{k.adoption_rate_raw && <> · 旧口径 {pct(k.adoption_rate_raw.value)}</>}</>}
          hint="AI 写好了建议、我们发的是正式答复的提问里，用了 AI 建议的比例：原样、小改、删掉尾巴或链接、意思一样都算。「收到」「稍等，我看下」「麻烦发下截图」这类接住和追问不算；AI 还没写好就发的也不算，单列在「AI 没赶上」。口径和「采纳统计」一致。旧口径：工作台发出的全部回复都算分母，收到、稍等也算没采纳" />
        <Tile label="AI 没答上" value={pct(k.ai_missed_rate.value)} kpi={k.ai_missed_rate} kind="rate" lowerBetter
          sub={<>{k.ai_late_rate && <>另有 AI 没赶上 {pct(k.ai_late_rate.value)} · </>}{k.ai_missed_rate_raw && <>旧口径 {pct(k.ai_missed_rate_raw.value)}</>}</>}
          hint="所有需要回复的提问里，AI 写好了建议、我们正式答复却没用上（或转同事、转工单）的比例，这些进了知识库「待补知识」；收到、稍等、追问不算。AI 没赶上：正式答复里，发出时 AI 还没写好的比例，看的是快慢，另算，不在没答上里。旧口径：分母一样，收到、稍等、追问也算没答上" />
        <Tile label="首次响应（中位数）" value={dur(k.first_response_median.value)} kpi={k.first_response_median} kind="time" lowerBetter
          sub={<>按自然时间 {dur(r.first_response.natural_median)}</>} hint="客户开口到我方第一次回复，按工作时间（工作日 9:00–18:30）算；一半的会话比这个快" />
        <Tile label="解决时长（中位数）" value={dur(k.resolve_median.value)} kpi={k.resolve_median} kind="time" lowerBetter
          sub={<>还没结束 {n(r.resolve.open)} 个会话</>} hint="客户开口到会话结束，按工作时间算" />
        <Tile label="超时和漏回" value={n(k.overdue.value)} kpi={k.overdue} kind="count" lowerBetter
          sub={<>超过 {overdueMinutes} 分钟才回 {n(m.overdue.late)} · 没回就结束 {n(m.overdue.closed_unreplied)}</>} hint="工作时间里超时才回、到现在没回、会话结束时还没回的提问" />
        <Tile label="发送成功率" value={pct(k.send_success_rate.value)} kpi={k.send_success_rate} kind="rate"
          sub={<>新建工单 {n(k.tickets_created.value)} 张</>} hint="工作台点发送后，发送电脑、钉钉、飞书、泡泡报已发出的比例" />
      </div>

      <div className="ops-grid-2">
        <Card title="会话和提问" sub={points.length < m.daily.length ? "按周合计" : "按天"}>
          <div className="ops-legend">{VOLUME.map((s) => <button key={s.key} disabled><i style={{ background: s.color }} />{s.label}</button>)}</div>
          <LineChart data={volume} series={VOLUME} ariaLabel="会话和客户提问的走势" />
        </Card>
        <Card title="分渠道、分组" sub="一个会话两组一起处理时两组都算">
          <div className="mx-sub-title">渠道</div>
          <Bars rows={m.breakdown.channel.map((c) => ({ label: c.label, value: c.conversations, note: `提问 ${n(c.rounds)}` }))} unit=" 个会话" />
          <div className="mx-sub-title">分组</div>
          <Bars rows={m.breakdown.team.map((c) => ({ label: c.label, value: c.conversations, note: `提问 ${n(c.rounds)}` }))} unit=" 个会话" />
        </Card>
      </div>

      <div className="ops-grid-2">
        <Card title="AI 建议用得怎么样"
          sub={ai.answers_ai !== undefined
            ? `AI 写好了建议的正式答复共 ${n(ai.answers_ai)} 条${ai.same_meaning ? `（含 ${n(ai.same_meaning)} 条换了说法但意思一样，算采纳）` : ""}`
            : `工作台发出 ${n(ai.workbench_replies)} 条回复，AI 建议的去向`}>
          <div className="split-card"><AdoptionSplit ai={ai} /></div>
          <div className="ops-legend">{RATES.map((s) => <button key={s.key} disabled><i style={{ background: s.color }} />{s.label}</button>)}</div>
          <LineChart data={rates} series={RATES} yMax={100} format={(v) => `${v}%`} ariaLabel="采纳率和工作台回复占比的走势" />
        </Card>
        <Card title="AI 判断和自我迭代">
          <dl className="mx-kv">
            <div><dt>AI 有把握的提问</dt><dd>{ai.rounds ? pct(ai.confident / ai.rounds) : "—"}</dd><small>{n(ai.confident)} / {n(ai.rounds)}</small></div>
            <div><dt>AI 判为不用回复</dt><dd>{n(ai.dismissed_auto)}</dd><small>被改回要回复 {n(ai.reopened)}，客服手动标 {n(ai.dismissed_manual)}</small></div>
            <div><dt>经 AI 对话改写</dt><dd>{n(ai.via_chat)}</dd><small>客服说要点，AI 写成回复</small></div>
            <div><dt>AI 没答上</dt><dd>{n(ai.missed.total)}</dd><small>改写 {ai.missed.rewritten} · 自己写 {ai.missed.own} · 转同事 {ai.missed.transfer} · 升级 {ai.missed.escalated}{ai.missed.ticket ? ` · 转工单 ${ai.missed.ticket}` : ""}</small></div>
            <div><dt>转接、拉同事</dt><dd>{n(ai.transfers)}</dd><small>次</small></div>
          </dl>
          <div className="mx-sub-title">同类问题第二次答上了吗</div>
          <p className="mx-note">
            AI 用上自己沉淀的知识（审核过的工作台知识、以前的回复）给了 <b>{n(ai.self_knowledge.suggestions)}</b> 条建议，
            发出 {n(ai.self_knowledge.replied)} 条，采纳率 <b>{pct(ai.self_knowledge.adoption_rate)}</b>；
            没用上的采纳率 {pct(ai.self_knowledge.others_adoption_rate)}。
          </p>
          <div className="mx-sub-title">知识沉淀</div>
          <dl className="mx-kv">
            <div><dt>新候选知识</dt><dd>{n(m.knowledge.candidates)}</dd><small>已收录 {n(m.knowledge.approved)}（自动 {n(m.knowledge.auto_approved)}）· 待人工审核 {n(m.knowledge.pending_review)} · 没通过 {n(m.knowledge.rejected)}</small></div>
            <div><dt>写进售后数字人</dt><dd>{n(m.knowledge.synced)}</dd><small>条</small></div>
          </dl>
          {m.knowledge.eval.length > 0 && (
            <p className="mx-note">
              每周评测：{m.knowledge.eval.map((e) => `${md(beijingDate(new Date(e.at)))} ${pct(e.pass_rate)}`).join(" → ")}（通过率）
            </p>
          )}
        </Card>
      </div>

      <div className="ops-grid-even">
        <Card title="我们回了什么" sub={`采纳率只看正式答复。${ai.followups ? `先接住、后来又正式答复的 ${n(ai.followups)} 轮，按正式答复算；` : ""}AI 还没写好就发了正式答复的 ${n(ai.late ?? 0)} 条，算 AI 没赶上`}>
          <ReplyKinds ai={ai} />
        </Card>
        <Card title="没用 AI 建议的原因" sub="同事发出自己写的答复后选的（选填）">
          <UnusedReasons reasons={ai.unused_reasons} />
        </Card>
      </div>

      {m.products && (
        <Card title="分产品线" sub="按 AI 查知识时认定的产品分：有数、知数、数据中台；跨产品或没认出来的单列">
          <ProductTable rows={m.products} />
        </Card>
      )}

      <div className="ops-grid-even">
        {m.missed_groups && (
          <Card title="AI 没答上最多的群" sub="请群负责人在客户档案卡的「团队补充」里写上版本、变更限制和正在跟进的事，AI 写建议会参考。点群名打开这个群">
            <MissedGroups rows={m.missed_groups} onOpenChat={onOpenChat} />
          </Card>
        )}
        <BlindCard />
      </div>

      <div className="ops-grid-even">
        <Card title="首次响应" sub={`${n(r.first_response.count)} 个客户开口的会话，按自然时间分段（客户感受到的等待）`}>
          <Bars rows={r.buckets.map((b) => ({ label: b.label, value: b.count }))} unit=" 个" />
          <p className="ops-foot">
            工作时间口径：中位数 {dur(r.first_response.median)}，九成在 {dur(r.first_response.p90)} 内；
            自然时间：中位数 {dur(r.first_response.natural_median)}，九成在 {dur(r.first_response.natural_p90)} 内。
            解决时长中位数 {dur(r.resolve.median)}（自然 {dur(r.resolve.natural_median)}）。
          </p>
        </Card>
        <Card title="经常被晾着的群" sub={`工作时间里超过 ${overdueMinutes} 分钟才回、或没回的提问最多的群`}>
          {m.overdue.groups.length ? (
            <div className="stats-table-wrap">
              <table className="stats-table">
                <thead><tr><th>群</th><th className="num">超时</th><th className="num">没回</th><th>最近一次</th><th>处理人</th></tr></thead>
                <tbody>
                  {m.overdue.groups.map((g) => (
                    <tr key={g.channel + g.group_id}>
                      <td className="mx-ellipsis" title={g.group_name}>{g.group_name}<small className="ops-minor"> {CHANNEL_LABEL[g.channel]}{g.customer ? ` · ${g.customer}` : ""}</small></td>
                      <td className="num">{g.late || "—"}</td>
                      <td className={`num ${g.unreplied ? "mx-warn" : ""}`}>{g.unreplied || "—"}</td>
                      <td className="ops-time">{clock(g.last_at)}</td>
                      <td>{g.assignee ?? "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : <p className="empty">这段时间没有超时或漏回</p>}
        </Card>
      </div>

      <Card title="问题分类热点"
        sub={m.topics.unlabeled ? `会话结束后 AI 把聊天整理成问题再归类；还有 ${n(m.topics.unlabeled)} 个会话在排队整理` : "会话结束后 AI 把聊天整理成问题再归类，按产品、问题类别和模块数"}>
        <div className="mx-topics">
          <div>
            <div className="mx-sub-title">产品</div>
            <Bars rows={m.topics.products.map((p) => ({ label: p.key, value: p.count, prev: p.prev }))} />
          </div>
          <div>
            <div className="mx-sub-title">问题类别</div>
            <Bars rows={m.topics.categories.map((p) => ({ label: p.key || "没分出来", value: p.count, prev: p.prev }))} />
          </div>
          <div>
            <div className="mx-sub-title">问题最多的模块</div>
            <Bars rows={m.topics.modules.map((p) => ({ label: `${p.product} · ${p.module || "其他"}`, value: p.count, prev: p.prev }))} />
          </div>
        </div>
      </Card>

      <Card title="按人" sub="会话、首次响应、超时按分到的人算（两组一起处理时两人都算）；回复和采纳按实际点发送的人算，和「采纳统计」一致">
        <PeopleTable rows={m.breakdown.person} label="技术支持" />
      </Card>

      <div className="ops-grid-even">
        <Card title="工单和 EP">
          <dl className="mx-facts tight">
            <div><dt>新建工单</dt><dd>{n(m.tickets.created)}</dd></div>
            <div><dt>关闭</dt><dd>{n(m.tickets.closed)}<small>中位 {dur(m.tickets.close_median)}</small></dd></div>
            <div><dt>现在没关的</dt><dd>{n(m.tickets.open)}</dd></div>
            <div><dt>超时</dt><dd>{n(m.tickets.first_breached + m.tickets.resolve_breached)}<small>响应 {m.tickets.first_breached} · 解决 {m.tickets.resolve_breached}</small></dd></div>
          </dl>
          <dl className="mx-facts tight">
            <div><dt>提给研发的 EP</dt><dd>{n(m.tickets.ep.filed)}</dd></div>
            <div><dt>EP 有结果</dt><dd>{n(m.tickets.ep.closed)}<small>中位 {dur(m.tickets.ep.close_median)}</small></dd></div>
            <div><dt>EP 还在处理</dt><dd>{n(m.tickets.ep.open)}</dd></div>
          </dl>
          {m.tickets.by_product.length > 0 && <Bars rows={m.tickets.by_product.map((p) => ({ label: p.key || "没填产品", value: p.count }))} unit=" 张" />}
        </Card>
        <Card title="发送电脑和渠道" sub="工作台点发送以后，到群里真正发出去">
          {m.sending.rows.length ? (
            <div className="stats-table-wrap">
              <table className="stats-table">
                <thead>
                  <tr>
                    <th>发送方</th><th className="num">条数</th><th className="num">成功率</th><th className="num">失败</th>
                    <th className="num" title="领到任务到发出（中位数 / 九成）">发送耗时</th><th className="num" title="点发送到被领走">排队</th>
                    <th className="num">自动重试</th><th className="num" title="企业微信要扫码登录或验证的告警次数">要扫码</th>
                  </tr>
                </thead>
                <tbody>
                  {m.sending.rows.map((s) => (
                    <tr key={s.channel + ":" + s.key}>
                      <td>{s.name}<small className="ops-minor"> {CHANNEL_LABEL[s.channel]}</small></td>
                      <td className="num">{n(s.tasks)}</td>
                      <td className={`num ${s.success_rate !== null && s.success_rate < 0.95 ? "mx-warn" : ""}`}>{pct(s.success_rate)}</td>
                      <td className="num">{s.failed + s.manual || "—"}</td>
                      <td className="num">{dur(s.median_seconds)} / {dur(s.p90_seconds)}</td>
                      <td className="num">{dur(s.queue_median_seconds)}</td>
                      <td className="num">{s.auto_retries || "—"}</td>
                      <td className={`num ${s.scan_alerts ? "mx-warn" : ""}`}>{s.scan_alerts || "—"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : <p className="empty">这段时间没有发送记录</p>}
        </Card>
      </div>

      <Card title="按客户" sub="客户反馈是 AI 看会话末尾客户的反应判断的：明确感谢或确认解决算好评，抱怨或反复催算差评。点客户名看问题清单">
        {m.customers.length ? (
          <div className="stats-table-wrap">
            <table className="stats-table">
              <thead>
                <tr>
                  <th>客户</th><th className="num">群</th><th className="num">会话</th><th className="num">提问</th><th className="num">问题</th>
                  <th className="num">工单</th><th className="num">首次响应</th><th className="num">超时漏回</th><th className="num">好评 / 差评</th><th>最近</th>
                </tr>
              </thead>
              <tbody>
                {m.customers.map((c) => (
                  <tr key={c.customer ?? "—"}>
                    <td>{c.customer ? <button className="ops-entity" onClick={() => toCustomer(c.customer!)}>{c.customer}</button> : <span className="ops-minor">没对上客户的群</span>}</td>
                    <td className="num">{n(c.groups)}</td>
                    <td className="num">{n(c.conversations)}</td>
                    <td className="num">{n(c.rounds)}</td>
                    <td className="num">{n(c.issues)}</td>
                    <td className="num">{c.tickets || "—"}</td>
                    <td className="num">{dur(c.first_response_median)}</td>
                    <td className={`num ${c.overdue ? "mx-warn" : ""}`}>{c.overdue || "—"}</td>
                    <td className="num">
                      <span className={c.positive ? "ops-good" : ""}>{c.positive}</span> / <span className={c.negative ? "ops-down" : ""}>{c.negative}</span>
                    </td>
                    <td className="ops-time">{clock(c.last_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ) : <p className="empty">这段时间没有客户会话</p>}
      </Card>
      <p className="ops-foot ops-page-foot">北京时间 · 测试群不算 · 10 分钟内重复查看用同一份，更早算的先显示、后台同时重算 · 生成于 {clock(m.generated_at)}</p>
    </>
  );
}

const OVERDUE = 30;

/** 运营看板 · 运营指标：工作台自己的数据（会话、AI 建议、响应、问题分类、工单、发送、客户） */
export default function MetricsPage({ onOpenChat }: { onOpenChat?: (c: Channel, g: string) => void } = {}) {
  const [today] = useState(() => beijingDate());
  const [period, setPeriod] = useState<Period>("week");
  const [custom, setCustom] = useState(() => periodRange("week", beijingDate())!);
  const [team, setTeam] = useState("");
  const [channel, setChannel] = useState<MetricsQuery["channel"]>("");
  const [data, setData] = useState<Metrics | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [attempt, setAttempt] = useState(0);

  const range = period === "custom" ? custom : periodRange(period, today)!;
  const invalid = range.start > range.end;

  useEffect(() => {
    if (invalid) return;
    let live = true;
    setLoading(true);
    fetchMetrics({ start: range.start, end: range.end, team, channel })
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
  }, [range.start, range.end, team, channel, invalid, attempt]);

  const teams: [string, string][] = [["", "全部分组"], ...(data?.teams ?? []).map((t) => [t.id, t.name] as [string, string])];
  const labels = data?.labels;

  return (
    <div className="page-panel stats ops mx">
      <div className="ops-status">
        <div className="ops-status-text">
          <b>工作台运营指标</b>
          <span>企业微信、钉钉、飞书、泡泡接进工作台的会话，和上一段同样长的时间比</span>
          {labels && (
            <small>
              问题归类：已整理 {n(labels.labeled)} 个会话{labels.pending ? `，还有 ${n(labels.pending)} 个在排队` : ""}{labels.failed ? `，${n(labels.failed)} 个没整理成` : ""}
            </small>
          )}
        </div>
        <button className="refresh-btn" disabled={loading} onClick={() => setAttempt((v) => v + 1)}>{loading ? "正在计算…" : "刷新"}</button>
      </div>

      <div className="ops-filters">
        <Select label="时间段" value={period} onChange={(p) => {
          if (p === "custom") setCustom(range);
          setPeriod(p);
        }} options={PERIODS} />
        <Select label="分组" value={team} onChange={setTeam} options={teams} />
        <Select label="渠道" value={channel} onChange={setChannel} options={[["", "全部渠道"], ["wecom", "企业微信"], ["dingtalk", "钉钉"], ["feishu", "飞书"], ["popo", "泡泡"]]} />
        {period === "custom" && (
          <>
            <label className="ops-field"><span>开始</span><input type="date" max={today} value={custom.start} onChange={(e) => e.target.value && setCustom((c) => ({ ...c, start: e.target.value }))} /></label>
            <label className="ops-field"><span>结束</span><input type="date" max={today} value={custom.end} onChange={(e) => e.target.value && setCustom((c) => ({ ...c, end: e.target.value }))} /></label>
          </>
        )}
        <span className="ops-range">{slash(range.start)} — {slash(range.end)}{data && !invalid && <> · 上期 {slash(data.prev_start)} — {slash(data.prev_end)}</>}</span>
        <button className="link" onClick={() => { setPeriod("week"); setTeam(""); setChannel(""); }}>重置</button>
      </div>

      {invalid ? (
        <p className="ops-alert" role="alert">结束日期不能早于开始日期，请调整时间段。</p>
      ) : error && !data ? (
        <p className="error pad">指标没能加载：{error} <button className="link inline" onClick={() => setAttempt((v) => v + 1)}>重新加载</button></p>
      ) : !data ? (
        <p className="empty pad">正在计算…</p>
      ) : (
        <div className={`mx-body ${loading ? "loading" : ""}`}>
          {error && <p className="ops-alert" role="alert">新的数字没能加载（{error}），先显示上一次的。</p>}
          <Dashboard m={data} overdueMinutes={data.overdue.threshold_minutes || OVERDUE} onOpenChat={onOpenChat} />
        </div>
      )}
    </div>
  );
}
