import { Fragment, useCallback, useEffect, useMemo, useState } from "react";
import {
  checkMonitorNow,
  fetchMonitor,
  muteMonitorItem,
  saveMonitorSettings,
  sendMonitorTest,
  startMonitorDrill,
  stopMonitorDrill,
  type MonitorEvent,
  type MonitorItem,
  type MonitorOverview,
} from "./api";

function clock(iso: string | null) {
  if (!iso) return "—";
  const d = new Date(iso);
  const time = d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  return new Date().toDateString() === d.toDateString()
    ? time
    : `${d.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" })} ${time}`;
}

function ago(iso: string | null) {
  if (!iso) return "";
  const minutes = Math.max(0, Math.floor((Date.now() - Date.parse(iso)) / 60_000));
  if (minutes < 1) return "刚刚";
  if (minutes < 60) return `${minutes} 分钟`;
  const hours = Math.floor(minutes / 60);
  if (hours < 24) return `${hours} 小时${minutes % 60 ? ` ${minutes % 60} 分钟` : ""}`;
  return `${Math.floor(hours / 24)} 天${hours % 24 ? ` ${hours % 24} 小时` : ""}`;
}

function StateCell({ item, after }: { item: MonitorItem; after: number }) {
  if (item.status === "bad") {
    const told = item.muted
      ? "已关掉提醒"
      : item.notified_at
        ? `已泡泡通知 ${item.notify_count} 次，最近 ${clock(item.notified_at)}`
        : `持续 ${after} 分钟以上才通知`;
    return (
      <div className="mon-state">
        <span className="st err"><i className="st-dot bad" />出问题</span>
        <span className="mon-detail">{item.detail}</span>
        <span className="mon-told">{told}</span>
      </div>
    );
  }
  if (item.status === "idle")
    return (
      <div className="mon-state">
        <span className="st muted"><i className="st-dot off" />暂时看不出来</span>
        {item.detail && <span className="mon-told">{item.detail}</span>}
      </div>
    );
  if (item.status === "off") return <span className="st muted"><i className="st-dot off" />没启用</span>;
  return (
    <div className="mon-state">
      <span className="st"><i className="st-dot online" />正常</span>
      {item.detail && <span className="mon-told">{item.detail}</span>}
    </div>
  );
}

/** 告警正文是 Markdown（**粗体**、- 列表）：只认这两样，其余原样显示 */
function Body({ text }: { text: string }) {
  return (
    <div className="mon-body">
      {text.split("\n").filter(Boolean).map((line, i) => {
        const bullet = line.startsWith("- ");
        const parts = (bullet ? line.slice(2) : line).split(/\*\*(.+?)\*\*/g);
        return (
          <div key={i} className={bullet ? "li" : "h"}>
            {parts.map((p, j) => (j % 2 ? <b key={j}>{p}</b> : <Fragment key={j}>{p}</Fragment>))}
          </div>
        );
      })}
    </div>
  );
}

const KIND: Record<MonitorEvent["kind"], [string, string]> = {
  problem: ["出问题", "err"],
  repeat: ["还没恢复", "warn"],
  recovery: ["已恢复", "ok"],
  test: ["测试", "send"],
};

/** 团队设置 · 告警：各通道现在怎么样；出问题时用泡泡私聊通知谁、持续多久才报、多久再提醒；测试、演练、最近发过的告警。 */
export default function MonitorAlerts({ notify }: { notify: (text: string) => void }) {
  const [data, setData] = useState<MonitorOverview | null>(null);
  const [receivers, setReceivers] = useState<string[]>([]);
  const [after, setAfter] = useState("5");
  const [repeat, setRepeat] = useState("30");
  const [adding, setAdding] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [showOff, setShowOff] = useState(false);
  const [dirty, setDirty] = useState(false);

  const apply = useCallback((d: MonitorOverview, resetForm: boolean) => {
    setData(d);
    if (resetForm) {
      setReceivers(d.receivers);
      setAfter(String(d.after_minutes));
      setRepeat(String(d.repeat_minutes));
      setDirty(false);
    }
  }, []);

  useEffect(() => {
    fetchMonitor().then((d) => apply(d, true)).catch((e: Error) => notify(`加载失败：${e.message}`));
  }, [apply, notify]);

  useEffect(() => {
    const t = setInterval(() => {
      fetchMonitor().then((d) => apply(d, !dirty)).catch(() => undefined);
    }, 15_000);
    return () => clearInterval(t);
  }, [apply, dirty]);

  const run = async (name: string, fn: () => Promise<MonitorOverview>, done: string, resetForm = false) => {
    setBusy(name);
    try {
      apply(await fn(), resetForm);
      notify(done);
    } catch (e) {
      notify((e as Error).message);
    } finally {
      setBusy(null);
    }
  };

  const items = data?.items ?? [];
  const bad = items.filter((i) => i.status === "bad");
  const off = items.filter((i) => i.status === "off");
  const shown = showOff ? items : items.filter((i) => i.status !== "off");
  const names = useMemo(() => new Map((data?.people ?? []).map((p) => [p.email, p.name])), [data]);

  const add = () => {
    let v = adding.trim().toLowerCase();
    if (!v) return;
    const person = data?.people.find((p) => p.name === adding.trim());
    if (person) v = person.email;
    if (!v.includes("@")) v = `${v}@corp.netease.com`;
    if (!receivers.includes(v)) setReceivers([...receivers, v]);
    setAdding("");
    setDirty(true);
  };

  const save = () =>
    run(
      "save",
      () => saveMonitorSettings({ receivers, after_minutes: Number(after) || 5, repeat_minutes: Number(repeat) || 30 }),
      "告警设置已保存",
      true,
    );

  if (!data) return <div className="card fill"><p className="empty pad">加载中…</p></div>;

  return (
    <div className="monitor-stack">
      <div className="card">
        <div className="card-head">
          <div>
            <h3>
              各通道现在怎么样
              {items.length > 0 &&
                (bad.length ? (
                  <span className="mon-sum err">{bad.length} 项出问题</span>
                ) : (
                  <span className="mon-sum ok">全部正常</span>
                ))}
            </h3>
            <p className="sub">
              工作台每分钟检查一遍：企业微信收消息和两台发送电脑、钉钉、飞书机器人、泡泡机器人、EP 转发、AI 模型和知识检索、各个定时任务。
              一项出问题持续 {data.after_minutes} 分钟以上，就用泡泡机器人「技术支持小易」私聊发给下面的接收人；没恢复的 {data.repeat_minutes} 分钟后再提醒一次，
              之后间隔加倍（最长 {Math.round(data.repeat_max_minutes / 60)} 小时）；恢复正常时再发一次。同一轮出问题的几项合成一张卡片。
            </p>
          </div>
          <button disabled={busy === "check"} onClick={() => run("check", checkMonitorNow, "已重新检查一遍")}>
            {busy === "check" ? "检查中…" : "马上检查"}
          </button>
        </div>
        {!data.enabled && <p className="sub warn-text pad">后台关掉了通道监控（MONITOR_ENABLED=false），状态不会更新，也不会发泡泡。</p>}
        {data.check_error && <p className="sub err">上一轮检查出错：{data.check_error}</p>}
        <div className="table-wrap">
          <table className="t mon-table">
            <thead>
              <tr>
                <th>分类</th>
                <th>检查项</th>
                <th>现在</th>
                <th>从什么时候</th>
                <th title="关掉后这一项出问题不发泡泡，页面上照常显示">泡泡提醒</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((item, i) => (
                <tr key={item.key} className={item.status === "bad" ? "mon-bad" : item.status === "off" ? "inactive" : ""}>
                  <td className="muted">{i === 0 || shown[i - 1].group !== item.group ? item.group : ""}</td>
                  <td className="mon-name">{item.name}</td>
                  <td><StateCell item={item} after={data.after_minutes} /></td>
                  <td className="muted">
                    {item.status === "bad" ? `${clock(item.since)} 起，已 ${ago(item.since)}` : ""}
                  </td>
                  <td>
                    {item.status !== "off" && (
                      <label className="check">
                        <input
                          type="checkbox"
                          checked={!item.muted}
                          disabled={busy === item.key}
                          onChange={(e) =>
                            run(item.key, () => muteMonitorItem(item.key, !e.target.checked),
                              e.target.checked ? `「${item.name}」出问题会发泡泡` : `「${item.name}」出问题不再发泡泡`)
                          }
                        />
                        提醒
                      </label>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {items.length === 0 && <p className="empty pad">后台启动 1 分钟后做第一次检查，也可以点右上角「马上检查」</p>}
        </div>
        <p className="sub pad">
          上次检查 {clock(data.checked_at)}
          {off.length > 0 && (
            <>
              {" · "}
              <button className="link" onClick={() => setShowOff(!showOff)}>
                {showOff ? "收起没启用的" : `还有 ${off.length} 项没启用`}
              </button>
            </>
          )}
        </p>
      </div>

      <div className="card">
        <div className="card-head">
          <div>
            <h3>泡泡告警发给谁</h3>
            <p className="sub">
              写公司邮箱（只写前缀会自动补 @corp.netease.com），或选同事。接收人要在泡泡机器人「技术支持小易」的可使用范围里，不在范围里的发不出去（测试时会报 65612）。
            </p>
          </div>
        </div>
        {!data.popo_ready && <p className="sub warn-text">后台还没配泡泡机器人凭据，告警发不出去。</p>}
        <div className="chips">
          {receivers.map((r) => (
            <span key={r} className="chip">
              {names.get(r) ? <>{names.get(r)} <small>{r}</small></> : r}
              <button
                className="link"
                title="去掉"
                onClick={() => {
                  setReceivers(receivers.filter((x) => x !== r));
                  setDirty(true);
                }}
              >
                ×
              </button>
            </span>
          ))}
          {receivers.length === 0 && <span className="sub warn-text">还没有接收人，出问题不会发给任何人</span>}
        </div>
        <div className="mon-form">
          <span className="inline-new">
            <input
              list="mon-people"
              placeholder="公司邮箱或同事姓名"
              value={adding}
              onChange={(e) => setAdding(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && add()}
            />
            <datalist id="mon-people">
              {data.people.map((p) => (
                <option key={p.email} value={p.email}>{p.name}</option>
              ))}
            </datalist>
            <button disabled={!adding.trim()} onClick={add}>加上</button>
          </span>
          <label className="mon-num">
            持续
            <input type="number" min={1} max={120} value={after} onChange={(e) => { setAfter(e.target.value); setDirty(true); }} />
            分钟以上才报
          </label>
          <label className="mon-num">
            没恢复时
            <input type="number" min={5} max={1440} value={repeat} onChange={(e) => { setRepeat(e.target.value); setDirty(true); }} />
            分钟后再提醒
          </label>
        </div>
        <div className="mon-actions">
          <button className="primary" disabled={!dirty || busy === "save"} onClick={save}>保存</button>
          <button
            disabled={busy === "test" || dirty || data.receivers.length === 0}
            title={dirty ? "先保存" : undefined}
            onClick={() => run("test", sendMonitorTest, `测试告警已发给 ${data.receivers.length} 人，去泡泡里看看`)}
          >
            发一条测试
          </button>
          {data.drill ? (
            <button disabled={busy === "drill"} onClick={() => run("drill", stopMonitorDrill, "演练结束，下一轮检查时会发「已恢复」")}>
              结束演练
            </button>
          ) : (
            <button
              disabled={busy === "drill" || data.receivers.length === 0}
              title="模拟一项出问题，走一遍真的通知流程：1 分钟后发「出问题」，3 分钟后自动恢复再发「已恢复」"
              onClick={() => run("drill", () => startMonitorDrill(3), "演练开始：1 分钟后会收到「出问题」，3 分钟后收到「已恢复」")}
            >
              演练 3 分钟
            </button>
          )}
          {data.drill && <span className="sub">演练中，{clock(data.drill.until)} 自动恢复</span>}
          {dirty && <span className="sub warn-text">改了还没保存</span>}
        </div>
      </div>

      <div className="card">
        <div className="card-head">
          <div>
            <h3>最近发出的告警</h3>
            <p className="sub">最近 20 条，包括测试和演练。</p>
          </div>
        </div>
        {data.events.length === 0 ? (
          <p className="empty pad">还没发过告警</p>
        ) : (
          <div className="mon-events">
            {data.events.map((e) => (
              <div key={e.id} className="mon-event">
                <div className="mon-event-head">
                  <span className={`badge ${KIND[e.kind][1]}`}>{KIND[e.kind][0]}</span>
                  <b>{e.title}</b>
                  <span className="muted">{clock(e.created_at)}</span>
                </div>
                <Body text={e.body} />
                <div className={e.ok ? "sub" : "sub err"}>
                  {e.ok ? `已发给 ${e.receivers.map((r) => names.get(r) ?? r).join("、")}` : `没发出去：${e.error}`}
                  {e.ok && e.error ? `（部分没发出：${e.error}）` : ""}
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
