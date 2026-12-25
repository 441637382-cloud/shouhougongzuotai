import { useCallback, useEffect, useRef, useState } from "react";
import {
  call,
  fetchDingTalkChats,
  fetchDingTalkLogin,
  fetchSendState,
  logoutDingTalk,
  startDingTalkLogin,
  syncDingTalkChat,
  type DingTalkChat,
  type DingTalkLogin,
  type DingTalkState,
} from "./api";

function when(iso: string | null) {
  if (!iso) return "—";
  const d = new Date(iso);
  const time = d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  return new Date().toDateString() === d.toDateString()
    ? time
    : `${d.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" })} ${time}`;
}

function AccountState({ s }: { s: DingTalkState | null | undefined }) {
  if (!s?.enabled) return <span className="st muted"><i className="st-dot off" />钉钉还没开</span>;
  if (!s.logged_in) return <span className="st warn-text"><i className="st-dot away" />{s.detail || "还没登录钉钉账号"}</span>;
  const who = [s.account_name, s.corp_name].filter(Boolean).join(" · ");
  if (s.ready) return <span className="st"><i className="st-dot online" />在线{who ? `（${who}）` : ""}</span>;
  return <span className="st warn-text"><i className="st-dot away" />{who ? `${who}：` : ""}{s.detail || "没连上"}</span>;
}

/** 登录钉钉账号：工作台给一个网址和确认码，用专用钉钉账号打开网址、核对确认码后点同意 */
function LoginBox({ account, notify, onDone }: { account: DingTalkState; notify: (text: string) => void; onDone: () => void }) {
  const [login, setLogin] = useState<DingTalkLogin | null>(null);
  const [busy, setBusy] = useState(false);
  const doneRef = useRef(onDone);
  doneRef.current = onDone;

  // 等确认时每 3 秒看一次：同意了就刷新账号状态
  useEffect(() => {
    if (login?.state !== "waiting") return;
    const timer = setInterval(() => {
      fetchDingTalkLogin()
        .then((l) => {
          setLogin(l);
          if (l.state === "done") {
            notify("钉钉账号登录好了，开始收群消息");
            doneRef.current();
          }
        })
        .catch(() => undefined);
    }, 3000);
    return () => clearInterval(timer);
  }, [login?.state, notify]);

  // 页面刷新后接着显示还在等确认的那次登录
  useEffect(() => {
    fetchDingTalkLogin()
      .then((l) => l.state === "waiting" && setLogin(l))
      .catch(() => undefined);
  }, []);

  const start = async () => {
    setBusy(true);
    try {
      setLogin(await startDingTalkLogin());
    } catch (e) {
      notify(`开始登录失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  const logout = async () => {
    if (!window.confirm("退出后工作台收不到钉钉群消息，也发不了，确定退出这个钉钉账号吗？")) return;
    setBusy(true);
    try {
      await logoutDingTalk();
      notify("已退出钉钉账号");
      onDone();
    } catch (e) {
      notify(`退出失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  if (login?.state === "waiting") {
    return (
      <div className="dingtalk-login">
        <b>用工作台专用的钉钉账号确认登录</b>
        <ol>
          <li>
            点开这个网址，按页面提示用工作台专用的钉钉账号登录：
            {login.url ? (
              <a href={login.url} target="_blank" rel="noreferrer">{login.url}</a>
            ) : (
              <span className="muted">正在向钉钉要网址…</span>
            )}
          </li>
          {login.code && (
            <li>
              核对页面上的确认码是 <code className="login-code">{login.code}</code>
            </li>
          )}
          <li>选这个账号所在的组织，点同意。同意后这里会自动变成「在线」。</li>
        </ol>
        <p className="muted note">10 分钟内有效，过期了重新点「登录钉钉账号」就行。</p>
      </div>
    );
  }

  return (
    <div className="dingtalk-login-actions">
      {(login?.state === "failed" || login?.state === "expired") && (
        <span className="send-error">
          {login.state === "expired" ? "上次登录过期了，没有确认" : `上次登录没成功：${login.error ?? "原因不明"}`}
        </span>
      )}
      {account.logged_in ? (
        <button className="link" disabled={busy} onClick={logout} title="换账号或停用时用；退出后要重新登录才能收发">
          退出这个账号
        </button>
      ) : (
        <button className="primary" disabled={busy} onClick={start}>
          {busy ? "请稍候…" : "登录钉钉账号"}
        </button>
      )}
    </div>
  );
}

/** 团队设置 · 钉钉群：工作台用一个钉钉账号收发它所在群的消息；看账号在不在线、在哪些群，漏了可以补拉。 */
function LegacyChats({ admin, notify }: { admin: boolean; notify: (text: string) => void }) {
  const [account, setAccount] = useState<DingTalkState | null | undefined>(undefined);
  const [chats, setChats] = useState<DingTalkChat[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);

  const load = useCallback(() => {
    fetchSendState()
      .then((s) => setAccount(s.dingtalk ?? null))
      .catch(() => setAccount(null));
    fetchDingTalkChats()
      .then(setChats)
      .catch((e: Error) => notify(`加载钉钉群失败：${e.message}`))
      .finally(() => setLoaded(true));
  }, [notify]);

  useEffect(() => {
    load();
    const timer = setInterval(load, 30_000);
    return () => clearInterval(timer);
  }, [load]);

  const sync = async (c: DingTalkChat) => {
    setBusy(c.cid);
    try {
      const out = await syncDingTalkChat(c.cid);
      notify(out.created ? `补进来 ${out.created} 条消息` : "没有漏掉的消息");
      load();
    } catch (e) {
      notify(`补拉失败：${(e as Error).message}`);
    } finally {
      setBusy(null);
    }
  };

  const inGroups = chats.filter((c) => c.in_group);
  const testOnly = account?.allow_chats?.length ? new Set(account.allow_chats) : null;
  const receiveOnly = account?.receive_chats?.length ? account.receive_chats.length : 0;

  return (
    <div className="card fill">
      <div className="card-head">
        <div>
          <h3>钉钉群</h3>
          <p className="sub">
            {"原账号的登录和补拉仅适用于小易，" +
              "不管理小数、小帆。"}
          </p>
        </div>
      </div>
      <div className="feishu-bot">
        <span>钉钉账号：</span>
        <AccountState s={account} />
        {account?.last_event_at && <span className="muted">最近收到消息 {when(account.last_event_at)}</span>}
        {testOnly && <span className="badge warn">上线测试中：只往 {testOnly.size} 个测试群发</span>}
        {receiveOnly > 0 && <span className="badge warn">只收 {receiveOnly} 个测试群的消息</span>}
      </div>
      {admin && account?.enabled && <LoginBox account={account} notify={notify} onDone={load} />}
      <div className="table-wrap feishu-chats">
        <table className="t">
          <thead>
            <tr>
              <th>群名</th>
              <th>账号</th>
              <th>负责人</th>
              <th>消息</th>
              <th>最近消息</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {inGroups.map((c) => (
              <tr key={c.cid} className={c.in_group ? "" : "muted"}>
                <td className="group-cell">
                  {c.name || <span className="muted">未命名的群</span>}
                  {c.external && <span className="ext">外部</span>}
                  {testOnly?.has(c.cid) && <span className="badge send">测试群</span>}
                  {c.last_error && <div className="send-error">{c.last_error}</div>}
                </td>
                <td>
                  {c.in_group ? (
                    <span className="st"><i className="st-dot online" />在群里 · {when(c.joined_at)} 发现</span>
                  ) : (
                    <span className="st muted"><i className="st-dot off" />已不在群里 · {when(c.left_at)}</span>
                  )}
                  {c.in_group && c.receiving === false && <div className="muted note">测试期暂不收这个群的消息</div>}
                </td>
                <td>{c.owner?.name ?? <span className="muted">没设</span>}</td>
                <td className="muted">{c.message_count}</td>
                <td className="muted">{when(c.last_message_at)}</td>
                <td className="row-actions">
                  {admin && c.in_group && c.receiving !== false && (
                    <button
                      className="link"
                      disabled={busy === c.cid}
                      title="把这个群最近 3 天的消息再拉一遍，补上漏掉的（已经有的不会重复）"
                      onClick={() => sync(c)}
                    >
                      {busy === c.cid ? "补拉中…" : "补拉消息"}
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {loaded && !inGroups.length && (
          <p className="empty pad">
            {!account?.enabled
              ? "钉钉还没开，开通后这里会列出工作台钉钉账号所在的群"
              : account.logged_in
                ? "这个钉钉账号还不在任何群里。把它拉进客户群后，这里就会出现"
                : "先在上面登录工作台专用的钉钉账号"}
          </p>
        )}
      </div>
      {inGroups.length > 0 && (
        <p className="sub pad">
          账号在 {inGroups.length} 个群里。
        </p>
      )}
    </div>
  );
}

const accounts = { legacy: "小易", operations: "小数 · 运维", support: "小帆 · 技术支持" };
interface GroupLink {
  cid: string;
  name: string;
  kind: "external" | "internal" | "unknown";
  slots: (keyof typeof accounts)[];
  recognized: string | null;
  candidates: string[];
  customer: string | null;
  source: string | null;
  listed: boolean;
  revision: string;
}
type Directory = { captured_at: string | null; synced_at: string | null; customers: string[]; groups: GroupLink[] };
const endpoint = "/api/dingtalk/group-links";

const filters = [["all", "全部"], ["legacy", "小易"], ["operations", "小数"], ["support", "小帆"]] as const;
type Filter = typeof filters[number][0];
type Draft = { q: string; choice: string | null; revision: string };

function Picker({ row, names, initial, pause, close, saved }: {
  initial?: Draft; pause: (draft: Draft) => void;
  row: GroupLink; names: string[]; close: () => void; saved: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [q, setQ] = useState(initial?.q ?? "");
  const [choice, choose] = useState(initial ? initial.choice : row.customer);
  const changed = choice !== row.customer || !!q;
  const later = () => changed ? pause({ q, choice, revision: row.revision }) : close();
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");
  useEffect(() => {
    const el = dialog.current!;
    el.showModal();
    return () => el.close();
  }, []);
  const key = q.normalize("NFKC").trim().toLowerCase();
  const options = names.filter((n) => n.normalize("NFKC").toLowerCase().includes(key));
  const save = async (customer: string | null) => {
    if (saving || (!customer && !window.confirm("清除关联后，自动匹配不会重新绑定。确定清除吗？"))) return;
    setSaving(true);
    try {
      const result = await call<GroupLink>(endpoint, { method: "PUT", body: JSON.stringify({ cid: row.cid, revision: row.revision, customer }) });
      if (result.cid !== row.cid || result.customer !== customer || result.source !== "manual") throw new Error("保存结果异常，请刷新核对");
      saved();
    } catch (e) {
      setError((e as Error).message);
      setSaving(false);
    }
  };
  return <dialog ref={dialog} className="ding-picker" aria-label="选择任务表客户" onCancel={(e) => { e.preventDefault(); if (!saving) later(); }}>
    <h3>选择任务表客户</h3>
    <p>{row.name} · {row.slots.map((s) => accounts[s]).join("、")}</p>
    <input autoFocus aria-label="搜索任务表客户" placeholder="搜索客户名称" value={q} disabled={saving} onChange={(e) => setQ(e.target.value)} />
    <div className="ding-options">
      {options.map((n) => <button type="button" key={n} aria-pressed={choice === n} disabled={saving} onClick={() => choose(n)}>
        {n}{choice === n && " ✓"}
      </button>)}
      {!options.length && <p className="muted">任务表中未找到该客户</p>}
    </div>
    <p>已选：{choice || "未选择"}</p>
    {error && <p role="alert" className="error">{error}</p>}
    <div className="ding-actions">
      {row.customer && <button className="link" disabled={saving} onClick={() => save(null)}>清除关联</button>}
      {changed && <button className="link" disabled={saving} onClick={later}>稍后继续</button>}
      <button className="link" disabled={saving} onClick={close}>取消</button>
      <button className="ding-save" disabled={saving || !choice || !names.includes(choice)} onClick={() => save(choice)}>
        {saving ? "保存中…" : "确认关联"}
      </button>
    </div>
  </dialog>;
}

export default function DingTalkChats({ admin, notify }: { admin: boolean; notify: (text: string) => void }) {
  const [data, setData] = useState<Directory>();
  const [error, setError] = useState("");
  const [editing, edit] = useState<GroupLink>();
  const [active, setActive] = useState<Filter>("all");
  const scroll = useRef<HTMLDivElement>(null);
  // 只在本页内暂存，按稳定群号和原始版本恢复，绝不串到同名群或覆盖他人的修改。
  const drafts = useRef(new Map<string, Draft>());
  const draftFor = (row: GroupLink) => {
    const pending = drafts.current.get(row.cid);
    return pending?.revision === row.revision ? pending : undefined;
  };
  const finish = () => {
    if (editing) drafts.current.delete(editing.cid);
    edit(undefined);
  };
  const [legacy, showLegacy] = useState(false);
  const seq = useRef(0);
  const load = useCallback(async () => {
    const n = ++seq.current;
    try {
      const d = await call<Directory>(endpoint);
      if (!d?.groups?.length || !d.customers?.length || !d.synced_at || !d.captured_at)
        throw new Error("未获取到完整群清单，请核对三号同步状态。");
      if (seq.current === n) { setData(d); setError(""); }
    } catch (e) {
      if (seq.current === n) setError((e as Error).message);
    }
  }, []);
  useEffect(() => {
    if (!admin || legacy || editing) return;
    void load();
    const timer = window.setInterval(() => { if (!document.hidden) void load(); }, 30000);
    return () => { seq.current++; window.clearInterval(timer); };
  }, [load, admin, legacy, editing]);
  // 目录按 cid 一群一行，多号共有群同时计入各自账号。
  const groups = data?.groups ?? [];
  const matching = (key: Filter) => key === "all" ? groups : groups.filter(g => g.slots.includes(key));
  const visible = matching(active);
  const stale = data?.captured_at && Date.now() - Date.parse(data.captured_at) >= 24 * 3600_000;
  if (!admin) return <LegacyChats admin={admin} notify={notify} />;
  if (legacy) return <>
    <button className="link" onClick={() => showLegacy(false)}>← 返回群客户关联</button>
    <LegacyChats admin={admin} notify={notify} />
  </>;
  return <div className="card fill ding-directory">
    <div className="card-head">
      <div>
        <h3>钉钉群</h3>
        {data?.captured_at && <p className="sub">在群 {data.groups.length} 个 · 已关联 {data.groups.filter(g => g.customer).length} 个 · 上次成功同步 {new Date(data.synced_at!).toLocaleString("zh-CN", { timeZone: "Asia/Shanghai", hour12: false })}（北京时间）</p>}
      </div>
      <button className="link" onClick={() => showLegacy(true)}>小易账号与消息</button>
    </div>
    {stale && <p role="status" className="warn-text">群清单已超过 24 小时，可能与实际在群情况不符，请先核对最新清单。</p>}
    {error && <p role="alert" className="error">{error} {data && "已保留上次成功清单。"} <button className="link" onClick={load}>重新加载</button></p>}
    {!error && !data && <p className="empty">正在读取群清单…</p>}
    {data && <div className="ding-filters" role="group" aria-label="按钉钉账号筛选">
      {filters.map(([key, label]) => <button key={key} type="button" aria-pressed={active === key}
        onClick={() => { setActive(key); scroll.current?.scrollTo(0, 0); }}>
        {label} <span>{matching(key).length}</span>
      </button>)}
    </div>}
    {data && !visible.length && <p className="empty" role="status">该账号暂无在群记录，请切换账号或查看全部。</p>}
    {data && visible.length > 0 && <div className="table-wrap" ref={scroll}>
      <table className="t"><thead><tr><th>群名</th><th>识别的客户</th><th>任务表对应客户</th></tr></thead>
        <tbody>{visible.map((g) => <tr key={g.cid}>
          <td>{g.name}<small>{g.slots.map(s => accounts[s]).join("、")}{g.kind === "internal" ? " · 内部群" : g.kind === "unknown" ? " · 类型待核" : ""}</small></td>
          <td>{g.recognized || <span className="muted">{g.candidates.length ? "待确认" : "未识别"}</span>}
            {!g.recognized && !!g.candidates.length && <small>{g.candidates.slice(0, 3).join("、")}</small>}</td>
          <td><div className="ding-choice"><div>{g.customer || (g.source === "manual" ? "已清除" : "未关联")}
            {g.customer && <small>{!g.listed ? "原绑定 · 任务表未找到" : g.source === "manual" ? "人工选择" : g.source === "ding_auto" ? "自动匹配" : "已有绑定"}</small>}</div>
            <button className="link" disabled={!!error} onClick={() => edit(g)}>{draftFor(g) ? "继续选择" : g.customer ? "改选" : "搜索选择"}</button>
          </div></td>
        </tr>)}</tbody>
      </table>
    </div>}
    {editing && data && <Picker row={editing} names={data.customers} initial={draftFor(editing)} close={finish}
      pause={draft => { drafts.current.set(editing.cid, draft); edit(undefined); }}
      saved={() => { finish(); notify("客户关联已保存"); }} />}
  </div>;
}
