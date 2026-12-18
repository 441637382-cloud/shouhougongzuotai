import { useCallback, useEffect, useMemo, useState } from "react";
import { CHANNEL_LABEL, type Channel, type Staff } from "../api";
import { beijingDate } from "../ops/data";
import { dur } from "../ops/metrics/format";
import { useVisibleInterval } from "../visible";
import { fetchLive, type LiveData, type LiveRange, type LiveRow } from "./api";
import "./live.css";

const RANGES: [LiveRange, string, string][] = [
  ["today", "今天", "今天 0 点到现在进来的会话"],
  ["offhours", "下班留言", "最近一段下班时间（上个工作日 18:30 后到上班前）客户发来的"],
  ["yesterday", "昨天", "昨天一整天进来的会话"],
  ["day", "选日期", "看某一天进来的会话"],
];

type Filter = "all" | "waiting" | "alert" | "offhours" | "unassigned";

// 报警规则存在浏览器里，各人按自己的习惯调；默认和运营指标一致
const RULES_KEY = "live-rules";
interface Rules {
  response_minutes: number;
  session_hours: number;
}
const DEFAULT_RULES: Rules = { response_minutes: 30, session_hours: 4 };

function loadRules(): Rules {
  try {
    const r = JSON.parse(localStorage.getItem(RULES_KEY) || "{}");
    return {
      response_minutes: Number(r.response_minutes) >= 1 ? Math.min(600, Math.round(r.response_minutes)) : DEFAULT_RULES.response_minutes,
      session_hours: Number(r.session_hours) >= 1 ? Math.min(240, Math.round(r.session_hours)) : DEFAULT_RULES.session_hours,
    };
  } catch {
    return DEFAULT_RULES;
  }
}

function saveRules(r: Rules) {
  try {
    localStorage.setItem(RULES_KEY, JSON.stringify(r));
  } catch {
    /* 浏览器禁用存储时只在这次打开里生效 */
  }
}

const parts = (iso: string) => {
  const p = new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }).formatToParts(new Date(iso));
  const get = (k: string) => p.find((x) => x.type === k)?.value ?? "";
  return { md: `${Number(get("month"))}-${Number(get("day"))}`, date: `${get("month")}-${get("day")}`, hm: `${get("hour")}:${get("minute")}`, hms: `${get("hour")}:${get("minute")}:${get("second")}` };
};

/** 北京时间的 时:分；和 ref 不是同一天时前面加上 月-日 */
function when(iso: string | null | undefined, ref?: string) {
  if (!iso) return "—";
  const t = parts(iso);
  return ref && parts(ref).date !== t.date ? `${t.md} ${t.hm}` : t.hm;
}

function ReplyCell({ r, minutes }: { r: LiveRow; minutes: number }) {
  const first = r.first_response_seconds !== null ? `，首次回复用了 ${dur(r.first_response_seconds)}` : "";
  const waited = r.waited_seconds !== null ? dur(r.waited_seconds) : "";
  const late = r.waited_seconds !== null && r.waited_seconds > minutes * 60;
  switch (r.reply_state) {
    case "replied":
      return (
        <span className="lv-reply ok" title={`客户要回的 ${r.asked} 条都回了${first}（按工作时间算）`}>
          已回{r.first_response_seconds !== null && <small>首次 {dur(r.first_response_seconds)}</small>}
        </span>
      );
    case "partial":
      return (
        <span className={`lv-reply ${late ? "bad" : "warn"}`} title={`回过，又有 ${r.waiting} 条还没回，最早那条等了 ${waited}（按工作时间算）`}>
          还有 {r.waiting} 条没回<small>等了 {waited}</small>
        </span>
      );
    case "waiting":
      return (
        <span className={`lv-reply ${late ? "bad" : "warn"}`} title={`客户的 ${r.waiting} 条消息还没回，最早那条等了 ${waited}（按工作时间算，下班时间不算）`}>
          没回{r.waiting > 1 && ` ${r.waiting} 条`}<small>等了 {waited}</small>
        </span>
      );
    case "missed":
      return (
        <span className="lv-reply bad" title={`会话结束时还有 ${r.closed} 条客户消息没回`}>
          结束时没回 {r.closed} 条
        </span>
      );
    case "started":
      return <span className="lv-reply muted" title="我方主动发起的会话，客户还没说话">我方发起</span>;
    default:
      return <span className="lv-reply muted" title="客户这段时间说的都不用回（打招呼、道谢等，AI 或同事标了无需回复）">不用回</span>;
  }
}

function StatusCell({ r }: { r: LiveRow }) {
  if (r.status === "ended") {
    return (
      <span className="lv-status ended" title={r.ended_by ? `${r.ended_by} 结束` : undefined}>
        已结束<small>{when(r.ended_at, r.arrived_at)}{r.ended_by && ` · ${r.ended_by}`}</small>
      </span>
    );
  }
  if (r.status === "unassigned") return <span className="lv-status wait" title="还没分给人：组里没人在线时先空着，有人上线自动分；管理员也可以手动分">等分配</span>;
  return <span className="lv-status open">进行中</span>;
}

function Handlers({ r, me }: { r: LiveRow; me: string }) {
  if (!r.handlers.length) return <span className="lv-none">还没人接</span>;
  return (
    <span className="lv-handlers">
      {r.handlers.map((h) => (
        <span key={h.id} className={`lv-handler ${h.id === me ? "me" : ""}`}
          title={h.assigned_at ? `${when(h.assigned_at, r.arrived_at)} ${h.how ? `${h.how}，到${h.name}手上` : `按规则分到${h.name}手上`}` : undefined}>
          <b>{h.name}{h.id === me && "（我）"}</b>
          {h.team && <small>{h.team}</small>}
          {h.assigned_at && <small className="lv-at">{when(h.assigned_at, r.arrived_at)} {h.how ?? "分到"}</small>}
        </span>
      ))}
    </span>
  );
}

function RulesBox({ rules, onChange }: { rules: Rules; onChange: (r: Rules) => void }) {
  const [draft, setDraft] = useState(rules);
  useEffect(() => setDraft(rules), [rules]);
  const apply = () => {
    const next = {
      response_minutes: Math.min(600, Math.max(1, Math.round(draft.response_minutes) || DEFAULT_RULES.response_minutes)),
      session_hours: Math.min(240, Math.max(1, Math.round(draft.session_hours) || DEFAULT_RULES.session_hours)),
    };
    onChange(next);
  };
  return (
    <details className="lv-rules">
      <summary>报警规则：响应超时 {rules.response_minutes} 分钟 · 会话超时 {rules.session_hours} 小时</summary>
      <div className="lv-rules-body">
        <ul>
          <li><b>坐席零回复</b>：客户问了，这次会话里我方一句没回（会话已结束，或第一条已经等过响应超时的时长）</li>
          <li><b>响应超时</b>：客户的消息超过下面的分钟数才回、到现在还没回，或会话结束时都没回</li>
          <li><b>会话超时</b>：从进来到最后一条消息（客户发的或我方回的）超过下面的小时数，也就是一个问题来回拖得久；只是开着没点结束不算</li>
        </ul>
        <p>时长都按工作时间算（工作日 9:00–18:30），下班时间发来的从下一次上班起算。规则只改你自己看到的。</p>
        <div className="lv-rules-form">
          <label>响应超时<input type="number" min={1} max={600} value={draft.response_minutes} onChange={(e) => setDraft({ ...draft, response_minutes: Number(e.target.value) })} />分钟</label>
          <label>会话超时<input type="number" min={1} max={240} value={draft.session_hours} onChange={(e) => setDraft({ ...draft, session_hours: Number(e.target.value) })} />小时</label>
          <button type="button" className="lv-apply" onClick={apply}>应用</button>
          <button type="button" className="link" onClick={() => onChange(DEFAULT_RULES)}>恢复默认</button>
        </div>
      </div>
    </details>
  );
}

/** 会话监控：今天（下班时间、某一天）进来的会话，几点进、分给谁、回没回、有没有超时。所有技术支持都能看 */
export default function LivePage({ me, onOpenChat }: { me: Staff; onOpenChat: (channel: Channel, groupId: string) => void }) {
  const [today, setToday] = useState(() => beijingDate());
  const [range, setRange] = useState<LiveRange>("today");
  const [day, setDay] = useState(today);
  const [rules, setRulesState] = useState<Rules>(loadRules);
  const [filter, setFilter] = useState<Filter>("all");
  const [mineOnly, setMineOnly] = useState(false);
  const [team, setTeam] = useState("");
  const [q, setQ] = useState("");
  const [data, setData] = useState<LiveData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  const setRules = (r: Rules) => {
    setRulesState(r);
    saveRules(r);
  };

  const load = useCallback(() => {
    setLoading(true);
    setToday(beijingDate());
    fetchLive({ range, day, ...rules })
      .then((d) => {
        setData(d);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, [range, day, rules]);

  useEffect(() => {
    setData((d) => (d && d.range === range ? d : null));
    load();
  }, [load, range]);

  // 今天、下班留言半分钟刷一次；看过去某一天时不用
  useVisibleInterval(load, 30_000, range === "today" || range === "offhours");

  const scoped = useMemo(() => {
    const words = q.trim().toLowerCase();
    return (data?.rows ?? []).filter((r) => {
      if (mineOnly && !r.mine) return false;
      if (team && !r.handlers.some((h) => h.team_id === team)) return false;
      if (!words) return true;
      const hay = [r.group_name, r.customer ?? "", ...r.handlers.map((h) => h.name)].join(" ").toLowerCase();
      return hay.includes(words);
    });
  }, [data, q, team, mineOnly]);

  const counts = useMemo(() => ({
    all: scoped.length,
    waiting: scoped.filter((r) => r.waiting > 0).length,
    alert: scoped.filter((r) => r.alerts.length > 0).length,
    offhours: scoped.filter((r) => r.off_hours).length,
    unassigned: scoped.filter((r) => r.status === "unassigned").length,
  }), [scoped]);

  const rows = useMemo(() => scoped.filter((r) =>
    filter === "all" ? true
      : filter === "waiting" ? r.waiting > 0
        : filter === "alert" ? r.alerts.length > 0
          : filter === "offhours" ? r.off_hours
            : r.status === "unassigned"), [scoped, filter]);

  const TILES: [Filter, string, string, string][] = [
    ["all", "进来的会话", "", "这段时间开始的会话，和之前就开着、这段时间客户又发了消息的会话"],
    ["waiting", "还在等回复", "warn", "客户的消息还没回的会话"],
    ["alert", "有报警", "bad", "坐席零回复、响应超时或会话超时的会话"],
    ["offhours", "下班时间进来", "night", "不在工作时间（工作日 9:00–18:30）进来的会话"],
    ["unassigned", "等分配", "warn", "还没分给人的会话"],
  ];

  const emptyText = filter !== "all" || q || team || mineOnly ? "没有符合条件的会话"
    : range === "offhours" ? "这段下班时间没有客户发消息" : range === "today" ? "今天还没有会话进来" : "这一天没有会话进来";

  return (
    <div className="page-panel stats lv">
      <div className="ops-status">
        <div className="ops-status-text">
          <b>{data ? `${data.label}进来的会话` : "会话监控"}</b>
          <span>每行一个会话：几点进来、分给谁、回没回、有没有超时。所有技术支持都能看，自己的群点一下进聊天。</span>
          {data && <small>更新于 {parts(data.now).hms}{range === "today" || range === "offhours" ? "，每半分钟自动刷新" : ""}</small>}
        </div>
        <button className="refresh-btn" disabled={loading} onClick={load}>{loading ? "正在刷新…" : "刷新"}</button>
      </div>

      <div className="lv-bar">
        <div className="lv-ranges" role="tablist" aria-label="看哪段时间">
          {RANGES.map(([k, label, tip]) => (
            <button key={k} type="button" role="tab" aria-selected={range === k} className={range === k ? "on" : ""} title={tip} onClick={() => setRange(k)}>
              {label}
            </button>
          ))}
          {range === "day" && (
            <input type="date" className="lv-day" max={today} value={day} aria-label="日期" onChange={(e) => e.target.value && setDay(e.target.value)} />
          )}
        </div>
        <RulesBox rules={rules} onChange={setRules} />
      </div>

      <div className="lv-tiles" role="group" aria-label="按情况筛">
        {TILES.map(([k, label, tone, tip]) => (
          <button key={k} type="button" className={`lv-tile ${tone} ${filter === k ? "on" : ""}`} aria-pressed={filter === k} title={tip} onClick={() => setFilter(filter === k && k !== "all" ? "all" : k)}>
            <span>{label}</span>
            <b>{data ? counts[k] : "—"}</b>
          </button>
        ))}
      </div>

      <div className="lv-filters">
        <input className="mx-search lv-search" type="search" placeholder="搜群名、客户、接待人" value={q} onChange={(e) => setQ(e.target.value)} aria-label="搜索" />
        <select className="lv-select" value={team} onChange={(e) => setTeam(e.target.value)} aria-label="分组">
          <option value="">全部分组</option>
          {(data?.teams ?? []).map((t) => <option key={t.id} value={t.id}>{t.name}</option>)}
        </select>
        <label className="mx-toggle"><input type="checkbox" checked={mineOnly} onChange={(e) => setMineOnly(e.target.checked)} />只看我接的</label>
        {(filter !== "all" || q || team || mineOnly) && (
          <button type="button" className="link" onClick={() => { setFilter("all"); setQ(""); setTeam(""); setMineOnly(false); }}>清除筛选</button>
        )}
        <span className="lv-count">{data ? `${rows.length} 个会话` : ""}</span>
      </div>

      {error && !data ? (
        <p className="error pad">没能加载：{error} <button className="link inline" onClick={load}>重新加载</button></p>
      ) : !data ? (
        <p className="empty pad">正在加载…</p>
      ) : (
        <>
          {error && <p className="ops-alert" role="alert">刚才没刷新成（{error}），先显示上一次的。</p>}
          {rows.length === 0 ? (
            <p className="empty pad lv-empty">{emptyText}</p>
          ) : (
            <div className="stats-table-wrap">
              <table className="stats-table lv-table">
                <thead>
                  <tr>
                    <th>进来</th>
                    <th>客户群</th>
                    <th>接待人</th>
                    <th title="这段时间客户要回的消息，我方回了没有（工作台发出、直接在群里回的都算）">回复</th>
                    <th>报警</th>
                    <th>状态</th>
                    <th aria-label="打开" />
                  </tr>
                </thead>
                <tbody>
                  {rows.map((r) => {
                    const open = () => r.can_open && onOpenChat(r.channel, r.group_id);
                    return (
                      <tr key={r.id} className={`${r.can_open ? "clickable" : "locked"} ${r.alerts.length ? "lv-alerted" : ""}`}
                        onClick={open} title={r.can_open ? "点一下打开这个群的聊天" : "这个群不归你，看不到聊天内容"}>
                        <td className="lv-time">
                          <b>{when(r.arrived_at, data.now)}</b>
                          <span className="lv-tags">
                            {r.off_hours && <span className="lv-tag night" title="不在工作时间（工作日 9:00–18:30）进来的">下班时间</span>}
                            {r.continued && <span className="lv-tag" title={`这次会话 ${when(r.opened_at, data.now)} 就开始了，这段时间客户又发了消息`}>{when(r.opened_at, data.now)} 开始</span>}
                          </span>
                        </td>
                        <td className="lv-group">
                          <span className="lv-name">
                            {r.channel !== "wecom" && <span className={`tag ${r.channel}`}>{CHANNEL_LABEL[r.channel]}</span>}
                            <b title={r.group_name}>{r.group_name || "（没有群名）"}</b>
                          </span>
                          <small>
                            {r.customer && <span className="lv-customer">{r.customer}</span>}
                            {r.last_text && <span className="lv-text" title={r.last_text}>客户：{r.last_text}</span>}
                            {!r.customer && !r.last_text && r.started_by && <span>{r.started_by} 发起</span>}
                          </small>
                        </td>
                        <td><Handlers r={r} me={me.id} /></td>
                        <td><ReplyCell r={r} minutes={data.response_minutes} /></td>
                        <td className="lv-alerts">
                          {r.alerts.length ? r.alerts.map((a) => (
                            <span key={a.kind} className={`lv-alert ${a.kind}`} title={a.detail}>{a.label}{a.count && a.count > 1 ? ` ${a.count}` : ""}</span>
                          )) : <span className="lv-none">—</span>}
                        </td>
                        <td><StatusCell r={r} /></td>
                        <td className="lv-go">{r.can_open ? <span aria-hidden>打开 ›</span> : null}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
          <p className="lv-foot">
            看到的是{me.role === "admin" ? "所有" : "所有人的"}会话；{me.role === "admin" ? "" : "别人的群只显示群名、人和时间，不带客户说的话；"}测试群不列。时长按工作时间算。
          </p>
        </>
      )}
    </div>
  );
}
