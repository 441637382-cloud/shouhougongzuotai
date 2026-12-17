import { useCallback, useEffect, useState } from "react";
import {
  fetchPopoChats,
  fetchSendState,
  fetchStaff,
  fetchTeams,
  setGroupName,
  setPopoChatReceiving,
  setTeamPopoOwner,
  type PopoChat,
  type PopoChats as Chats,
  type PopoState,
  type Staff,
  type Team,
} from "./api";

function when(iso: string | null) {
  if (!iso) return "—";
  const d = new Date(iso);
  const time = d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  return new Date().toDateString() === d.toDateString()
    ? time
    : `${d.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" })} ${time}`;
}

function AccountState({ s }: { s: PopoState | null | undefined }) {
  if (!s?.enabled) return <span className="st muted"><i className="st-dot off" />还没接泡泡</span>;
  if (s.ready) return <span className="st"><i className="st-dot online" />在线（{s.account_name}）</span>;
  return <span className="st warn-text"><i className="st-dot away" />{s.detail || "没连上"}</span>;
}

/** 泡泡（内部问题）负责人：每条产品线的组选一人，随时能改。没设的组交给设了的组里排第一的（BI 在前），和后端 routing.popo_owner 一致。 */
function PopoOwners({ teams, staff, notify, saved }: { teams: Team[]; staff: Staff[]; notify: (text: string) => void; saved: (t: Team) => void }) {
  const [busy, setBusy] = useState(false);
  const lines = teams.filter((t) => t.line);
  if (!lines.length) return null;
  const valid = (t: Team) => {
    const s = staff.find((x) => x.id === t.popo_owner_id);
    return !!s && s.active && s.role !== "developer" && s.team?.id === t.id;
  };
  const set = lines.filter((t) => t.popo_owner_id && valid(t)).sort((a, b) => Number(a.line !== "bi") - Number(b.line !== "bi"));
  const change = async (t: Team, id: string | null) => {
    setBusy(true);
    try {
      saved(await setTeamPopoOwner(t.id, id));
      const who = staff.find((s) => s.id === id)?.name;
      const rest = set.find((x) => x.id !== t.id);
      notify(
        who
          ? `${t.name}的内部问题负责人设为${who}，之后的泡泡会话和工单先给${who}`
          : rest
            ? `${t.name}不再设内部问题负责人，之后的泡泡会话交给${rest.popo_owner_name}`
            : `${t.name}不再设内部问题负责人，之后的泡泡会话按组给组里在线的人`,
      );
    } catch (e) {
      notify(`没改成：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="popo-owners">
      <div className="popo-owners-row">
        <b>内部问题负责人</b>
        {lines.map((t) => {
          const fallback = set.find((x) => x.id !== t.id);
          return (
            <label key={t.id}>
              <span>{t.name}</span>
              <select
                aria-label={`${t.name}的内部问题负责人`}
                value={t.popo_owner_id ?? ""}
                disabled={busy}
                onChange={(e) => change(t, e.target.value || null)}
              >
                <option value="">{fallback ? `不设（交给${fallback.popo_owner_name}）` : "不设"}</option>
                {staff
                  .filter((s) => (s.active && s.role !== "developer" && s.team?.id === t.id) || s.id === t.popo_owner_id)
                  .map((s) => (
                    <option key={s.id} value={s.id}>{s.name}</option>
                  ))}
              </select>
              {t.popo_owner_id && staff.length > 0 && !valid(t) && (
                <span className="warn-text">{t.popo_owner_name}已停用或换了组，现在不算数，请重新选</span>
              )}
            </label>
          );
        })}
      </div>
      <p className="sub">
        {set.length
          ? "同事在泡泡里的提问（私聊和群里）都算内部问题：会话和工单先给负责人；负责人不在线时，给同组在线、手上会话最少的人。在「群负责人」里单独设了人的群，按那里的。"
          : "还没设：泡泡会话按问题属于哪个组，给组里在线、手上会话最少的人。设了以后，会话和工单先给负责人。"}
      </p>
    </div>
  );
}

/** 团队设置 · 泡泡群：内部问题负责人；公用账号在不在线、收哪些群、每个群收全部消息还是只收 @ 的；查不到群名的由管理员填，某个群可以暂停接收。 */
export default function PopoChats({ notify }: { notify: (text: string) => void }) {
  const [account, setAccount] = useState<PopoState | null | undefined>(undefined);
  const [data, setData] = useState<Chats | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);
  const [teams, setTeams] = useState<Team[]>([]);
  const [staff, setStaff] = useState<Staff[]>([]);
  // 正在填群名的那个群
  const [naming, setNaming] = useState<{ id: string; name: string } | null>(null);

  const load = useCallback(() => {
    fetchSendState()
      .then((s) => setAccount(s.popo ?? null))
      .catch(() => setAccount(null));
    fetchPopoChats()
      .then(setData)
      .catch((e: Error) => notify(`加载泡泡群失败：${e.message}`))
      .finally(() => setLoaded(true));
    Promise.all([fetchTeams(), fetchStaff()])
      .then(([t, s]) => {
        setTeams(t);
        setStaff(s);
      })
      .catch((e: Error) => notify(`加载分组失败：${e.message}`));
  }, [notify]);

  useEffect(() => {
    load();
    const timer = setInterval(load, 30_000);
    return () => clearInterval(timer);
  }, [load]);

  const toggle = async (c: PopoChat) => {
    setBusy(c.group_id);
    try {
      await setPopoChatReceiving(c.group_id, !c.receiving);
      notify(c.receiving ? `${label(c)}已暂停：群里的消息先不进工作台` : `${label(c)}已恢复接收`);
      load();
    } catch (e) {
      notify(`没改成：${(e as Error).message}`);
    } finally {
      setBusy(null);
    }
  };

  const saveName = async () => {
    if (!naming || !naming.name.trim()) return;
    setBusy(naming.id);
    try {
      await setGroupName("popo", naming.id, naming.name.trim());
      notify("群名已保存");
      setNaming(null);
      load();
    } catch (e) {
      notify(`保存失败：${(e as Error).message}`);
    } finally {
      setBusy(null);
    }
  };

  const groups = data?.groups ?? [];
  const p2p = data?.p2p;
  const receive = account?.receive_groups;
  const testOnly = account?.allow_groups?.length ? new Set(account.allow_groups) : null;

  return (
    <div className="card fill">
      <div className="card-head">
        <div>
          <h3>泡泡群</h3>
          <p className="sub">
            同事在泡泡里私聊「{account?.account_name ?? "有数支持"}」，或在它所在的群里提问，消息会进工作台，回复也由它发出。没开通收全部消息的群，只收得到 @ 它的。
            收到第一条消息后，群会出现在下面；没显示群名的请照泡泡里的填一下，分给哪个组也看它。
          </p>
        </div>
      </div>
      <div className="feishu-bot">
        <span>账号：</span>
        <AccountState s={account} />
        {account?.last_event_at && <span className="muted">最近收到消息 {when(account.last_event_at)}</span>}
        {account?.enabled && (
          <span className="muted">
            私聊：{account.p2p_enabled ? (p2p ? `${p2p.count} 位同事${p2p.last_message_at ? `，最近 ${when(p2p.last_message_at)}` : ""}` : "已接入") : "暂未接入"}
          </span>
        )}
        {account?.enabled && receive === "none" && <span className="muted">群消息：暂未接入</span>}
        {testOnly && <span className="badge warn">上线测试中：只往 {testOnly.size} 个测试群发</span>}
      </div>
      <PopoOwners teams={teams} staff={staff} notify={notify} saved={(t) => setTeams((all) => all.map((x) => (x.id === t.id ? t : x)))} />
      <div className="table-wrap feishu-chats">
        <table className="t">
          <thead>
            <tr>
              <th>群名</th>
              <th>接收</th>
              <th>负责人</th>
              <th>消息</th>
              <th>最近消息</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {groups.map((c) => (
              <tr key={c.group_id} className={c.receiving ? "" : "muted"}>
                <td className="group-cell">
                  {naming?.id === c.group_id ? (
                    <form
                      className="name-edit"
                      onSubmit={(e) => {
                        e.preventDefault();
                        saveName();
                      }}
                    >
                      <input
                        autoFocus
                        value={naming.name}
                        maxLength={256}
                        placeholder="照泡泡里显示的群名填"
                        onChange={(e) => setNaming({ id: c.group_id, name: e.target.value })}
                        onKeyDown={(e) => e.key === "Escape" && setNaming(null)}
                      />
                      <button type="submit" className="primary" disabled={busy === c.group_id || !naming.name.trim()}>保存</button>
                      <button type="button" className="link" onClick={() => setNaming(null)}>取消</button>
                    </form>
                  ) : (
                    <>
                      {c.name || <span className="muted">群号 {c.group_id}</span>}
                      <button className="link" onClick={() => setNaming({ id: c.group_id, name: c.name ?? "" })}>
                        {c.name ? "改群名" : "填写群名"}
                      </button>
                      {testOnly?.has(c.group_id) && <span className="badge send">测试群</span>}
                    </>
                  )}
                  {c.last_error && <div className="send-error">{c.last_error}</div>}
                </td>
                <td>
                  {c.receiving ? (
                    <span className="st"><i className="st-dot online" />{c.all_messages ? "收全部消息" : "只收 @ 它的"}</span>
                  ) : (
                    <span className="st muted"><i className="st-dot off" />已暂停</span>
                  )}
                </td>
                <td>{c.owner?.name ?? <span className="muted">没设</span>}</td>
                <td className="muted">{c.message_count}</td>
                <td className="muted">{when(c.last_message_at)}</td>
                <td className="row-actions">
                  <button
                    className="link"
                    disabled={busy === c.group_id}
                    title={c.receiving ? "暂停后这个群的消息不进工作台，已有记录保留" : "恢复后这个群的消息重新进工作台"}
                    onClick={() => toggle(c)}
                  >
                    {c.receiving ? "暂停接收" : "恢复接收"}
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {loaded && groups.length === 0 && (
          <p className="empty pad">
            {!account?.enabled
              ? "泡泡还没接上，接上后这里会列出收到过消息的群"
              : receive === "none"
                ? "群消息还没接入，目前只收同事私聊的消息"
                : `还没收到过群消息。「${account?.account_name}」所在的群里有人 @ 它后，这里就会出现`}
          </p>
        )}
      </div>
    </div>
  );
}

const label = (c: PopoChat) => (c.name ? `「${c.name}」` : `群 ${c.group_id} `);
