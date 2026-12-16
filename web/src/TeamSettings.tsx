import { useCallback, useEffect, useState } from "react";
import {
  addStaff,
  bindSsoAccount,
  createStaffForSsoAccount,
  dismissSsoAccount,
  editStaff,
  fetchAuthState,
  fetchSsoAccounts,
  fetchStaff,
  fetchTeams,
  ROLE_LABEL,
  setTeamLead,
  setTeamOpsFor,
  type Role,
  type SsoAccount,
  type Staff,
  type Team,
} from "./api";
import GroupOwners from "./GroupOwners";
import Colleagues from "./Colleagues";
import GroupProducts from "./GroupProducts";
import SendAgents from "./SendAgents";
import FeishuChats from "./FeishuChats";
import PopoChats from "./PopoChats";
import DingTalkChats from "./DingTalkChats";
import MonitorAlerts from "./MonitorAlerts";

interface Props {
  me: Staff;
  notify: (text: string) => void;
}

type Draft = { name: string; username: string; password: string; role: Role; team_id: string; sso: string; email: string };
const EMPTY: Draft = { name: "", username: "", password: "", role: "support", team_id: "", sso: "", email: "" };

function lastSeen(iso: string | null) {
  if (!iso) return "还没登录过";
  const d = new Date(iso);
  const time = d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  return new Date().toDateString() === d.toDateString()
    ? `最近 ${time}`
    : `最近 ${d.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" })} ${time}`;
}

function StatusCell({ s, pwOn }: { s: Staff; pwOn: boolean }) {
  if (!s.active) return <span className="st muted">已停用</span>;
  // 开发不接会话，没有在线、离开之分，只看最近来没来过
  if (s.role === "developer" && (pwOn || s.sso_subject)) {
    return <span className="st muted" title="开发只看运营看板，不接会话">{lastSeen(s.last_seen)}</span>;
  }
  if (!pwOn && !s.sso_subject && s.has_password) {
    return (
      <span className="st muted" title="没绑公司账号、设过密码：平时登录不了，公司登录出故障、服务器上临时打开账号密码登录时才能用">
        只在应急时能用密码登录
      </span>
    );
  }
  if (!pwOn && !s.sso_subject) {
    return (
      <span className="st warn-text" title="第一次用网易账号登录时按工作台账号或姓名自动绑上；对不上的会出现在上面「等待绑定」，也可以点「编辑」直接填公司账号">
        还没绑公司账号
      </span>
    );
  }
  if (pwOn && !s.has_password && !s.sso_subject) return <span className="st warn-text">还没设密码，登录不了</span>;
  if (s.online) return <span className="st"><i className="st-dot online" />在线</span>;
  if (s.status === "away") return <span className="st"><i className="st-dot away" />离开</span>;
  return <span className="st muted"><i className="st-dot off" />不在线 · {lastSeen(s.last_seen)}</span>;
}

const TABS = ["成员", "群负责人", "群产品", "同事个人微信", "发送号", "飞书群", "钉钉群", "泡泡群", "告警"] as const;
type Tab = (typeof TABS)[number];

/** 团队设置（管理员）：成员、群负责人、群产品、同事的个人微信、发送号、飞书群、钉钉群、泡泡群、告警。
 * #team/alerts 直接打开「告警」，#team/scan/<发送电脑> 直接打开那台的二维码（泡泡告警卡片上的按钮用）。 */
export default function TeamSettings({ me, notify }: Props) {
  const [tab, setTab] = useState<Tab>(() =>
    location.hash === "#team/alerts" ? "告警" : location.hash.startsWith("#team/scan/") ? "发送号" : "成员",
  );
  return (
    <div className="settings">
      <div className="subtabs" role="tablist">
        {TABS.map((t) => (
          <button key={t} role="tab" aria-selected={tab === t} className={tab === t ? "on" : ""} onClick={() => setTab(t)}>
            {t}
          </button>
        ))}
      </div>
      {tab === "成员" ? (
        <Members me={me} notify={notify} />
      ) : tab === "群负责人" ? (
        <GroupOwners notify={notify} />
      ) : tab === "群产品" ? (
        <GroupProducts notify={notify} />
      ) : tab === "发送号" ? (
        <SendAgents notify={notify} />
      ) : tab === "飞书群" ? (
        <FeishuChats notify={notify} />
      ) : tab === "钉钉群" ? (
        <DingTalkChats admin={me.role === "admin"} notify={notify} />
      ) : tab === "泡泡群" ? (
        <PopoChats notify={notify} />
      ) : tab === "告警" ? (
        <MonitorAlerts notify={notify} />
      ) : (
        <Colleagues notify={notify} />
      )}
    </div>
  );
}

/** 成员、角色、分组。 */
function Members({ me, notify }: Props) {
  const [staff, setStaff] = useState<Staff[]>([]);
  const [teams, setTeams] = useState<Team[]>([]);
  const [adding, setAdding] = useState<Draft | null>(null);
  const [editing, setEditing] = useState<{ id: string; draft: Draft; active: boolean; sso: string } | null>(null);
  const [accounts, setAccounts] = useState<SsoAccount[]>([]);
  const [ssoOn, setSsoOn] = useState(false);
  // 能用账号密码登录（没配单点登录、或应急打开）时才有设密码的地方
  const [pwOn, setPwOn] = useState(false);
  const [busy, setBusy] = useState(false);

  const load = useCallback(() => {
    Promise.all([fetchStaff(), fetchTeams(), fetchSsoAccounts(), fetchAuthState()])
      .then(([s, t, a, auth]) => {
        setStaff(s);
        setTeams(t);
        setAccounts(a);
        setSsoOn(auth.sso_enabled);
        setPwOn(auth.password_login);
      })
      .catch((e: Error) => notify(`加载失败：${e.message}`));
  }, [notify]);

  useEffect(() => {
    load();
    const t = setInterval(load, 20_000);
    return () => clearInterval(t);
  }, [load]);

  const run = async (fn: () => Promise<unknown>, done: string) => {
    setBusy(true);
    try {
      await fn();
      notify(done);
      load();
      return true;
    } catch (e) {
      notify((e as Error).message);
      return false;
    } finally {
      setBusy(false);
    }
  };

  const saveNew = async () => {
    if (!adding) return;
    const { sso, password, ...body } = adding;
    const ok = await run(
      async () => {
        const s = await addStaff({
          ...body,
          ...(pwOn && password ? { password } : {}),
          team_id: body.team_id || null,
          email: body.email.trim() || null,
        });
        if (sso.trim()) await bindSsoAccount(sso.trim(), s.id);
      },
      pwOn
        ? `已添加${adding.name}，把账号和初始密码发给对方就能登录${sso.trim() ? "，也能用网易账号登录" : ""}`
        : `已添加${adding.name}，让对方用网易账号登录就行`,
    );
    if (ok) setAdding(null);
  };

  const saveEdit = async () => {
    if (!editing) return;
    const { id, draft, active, sso } = editing;
    const nextSso = draft.sso.trim().toLowerCase();
    const ok = await run(
      async () => {
        await editStaff(id, {
          name: draft.name,
          role: draft.role,
          ...(draft.team_id ? { team_id: draft.team_id } : { clear_team: true }),
          active,
          email: draft.email.trim(),
          ...(pwOn && draft.password ? { password: draft.password } : {}),
        });
        // 公司账号：换了就绑新的（旧的自动解除），清空就解除
        if (nextSso && nextSso !== sso) await bindSsoAccount(nextSso, id);
        else if (!nextSso && sso) await bindSsoAccount(sso, null);
      },
      pwOn && draft.password ? "已保存，密码已重设" : "已保存",
    );
    if (ok) setEditing(null);
  };

  const field = (d: Draft, set: (d: Draft) => void, withUsername: boolean) => ({
    name: <input value={d.name} maxLength={32} placeholder="姓名" onChange={(e) => set({ ...d, name: e.target.value })} />,
    username: withUsername ? (
      <input value={d.username} maxLength={64} placeholder={pwOn ? "登录账号" : "工作台账号"} onChange={(e) => set({ ...d, username: e.target.value })} />
    ) : null,
    role: (
      <select value={d.role} onChange={(e) => set(withRole(d, e.target.value as Role))}>
        {(Object.keys(ROLE_LABEL) as Role[]).map((r) => (
          <option key={r} value={r}>{ROLE_LABEL[r]}</option>
        ))}
      </select>
    ),
    email: <input value={d.email} maxLength={128} placeholder="公司或外包邮箱" onChange={(e) => set({ ...d, email: e.target.value })} />,
    sso: (
      <input value={d.sso} maxLength={64} placeholder="邮箱前缀，可不填" onChange={(e) => set({ ...d, sso: e.target.value })} />
    ),
    team: (
      <select value={d.team_id} onChange={(e) => set({ ...d, team_id: e.target.value })}>
        <option value="">不分组</option>
        {teams.map((t) => (
          <option key={t.id} value={t.id}>{t.name}</option>
        ))}
      </select>
    ),
  });

  // 选「开发」时分组跟着换成开发组；从开发改回别的角色时，开发组清掉，再自己选组
  const devTeam = teams.find((t) => t.is_dev);
  const withRole = (d: Draft, role: Role): Draft => {
    if (role === "developer" && devTeam) return { ...d, role, team_id: devTeam.id };
    if (role !== "developer" && devTeam && d.team_id === devTeam.id) return { ...d, role, team_id: "" };
    return { ...d, role };
  };
  // 开发组不接群：组长、运维搭档那张表里不列它
  const workTeams = teams.filter((t) => !t.is_dev);

  const activeCount = staff.filter((s) => s.active).length;
  // 配好单点登录、或者已经有人绑了公司账号时，显示「公司账号」一列
  const showSso = ssoOn || staff.some((s) => s.sso_subject);
  const pending = accounts.filter((a) => !a.staff_id);
  const freeStaff = staff.filter((s) => s.active && !s.sso_subject);

  return (
    <div className="members-stack">
      {pending.length > 0 && (
        <PendingAccounts accounts={pending} freeStaff={freeStaff} busy={busy} run={run} />
      )}
      <div className="card members-card">
        <div className="card-head">
          <div>
            <h3>成员 {activeCount} 人</h3>
            <p className="sub">管理员能管成员和设置、看全部会话；技术支持处理分给自己的会话；开发只看运营看板，不接会话和工单。负责人不在线时，会话分给同组的人。</p>
          </div>
          {!adding && (
            <button className="primary" onClick={() => { setAdding(EMPTY); setEditing(null); }}>添加成员</button>
          )}
        </div>
        <div className="table-wrap">
          <table className="t">
            <thead>
              <tr>
                <th>成员</th>
                <th>账号</th>
                {showSso && <th>公司账号</th>}
                <th>角色</th>
                <th>分组</th>
                <th title="一键提 EP、泡泡通知要用；公司邮箱、外包邮箱都行。没填时用绑定的网易账号带的邮箱">邮箱</th>
                <th>{pwOn && (adding || editing) ? "状态 / 密码" : "状态"}</th>
                <th />
              </tr>
            </thead>
            <tbody>
              {adding && (() => {
                const f = field(adding, setAdding, true);
                return (
                  <tr className="editing">
                    <td>{f.name}</td>
                    <td>{f.username}</td>
                    {showSso && <td>{f.sso}</td>}
                    <td>{f.role}</td>
                    <td>{f.team}</td>
                    <td>{f.email}</td>
                    <td>
                      {pwOn ? (
                        <input type="password" value={adding.password} maxLength={128} autoComplete="new-password" placeholder={ssoOn ? "初始密码，可不填" : "初始密码，至少 8 位"} onChange={(e) => setAdding({ ...adding, password: e.target.value })} />
                      ) : (
                        <span className="muted">用网易账号登录</span>
                      )}
                    </td>
                    <td className="row-actions">
                      <button className="primary" disabled={busy || !adding.name.trim() || !adding.username.trim() || (pwOn && !ssoOn && !adding.password)} onClick={saveNew}>添加</button>
                      <button disabled={busy} onClick={() => setAdding(null)}>取消</button>
                    </td>
                  </tr>
                );
              })()}
              {staff.map((s) => {
                if (editing?.id === s.id) {
                  const f = field(editing.draft, (d) => setEditing({ ...editing, draft: d }), false);
                  return (
                    <tr key={s.id} className="editing">
                      <td>{f.name}</td>
                      <td className="muted">{s.username}</td>
                      {showSso && <td>{f.sso}</td>}
                      <td>{f.role}</td>
                      <td>{f.team}</td>
                      <td>{f.email}</td>
                      <td>
                        <div className="edit-extra">
                          {pwOn && (
                            <input type="password" value={editing.draft.password} maxLength={128} autoComplete="new-password" placeholder={s.has_password ? "重设密码，不改就留空" : "设初始密码，至少 8 位"} onChange={(e) => setEditing({ ...editing, draft: { ...editing.draft, password: e.target.value } })} />
                          )}
                          <label className="check">
                            <input type="checkbox" checked={!editing.active} disabled={s.id === me.id} onChange={(e) => setEditing({ ...editing, active: !e.target.checked })} />
                            停用这个账号
                          </label>
                        </div>
                      </td>
                      <td className="row-actions">
                        <button className="primary" disabled={busy || !editing.draft.name.trim()} onClick={saveEdit}>保存</button>
                        <button disabled={busy} onClick={() => setEditing(null)}>取消</button>
                      </td>
                    </tr>
                  );
                }
                return (
                  <tr key={s.id} className={s.active ? "" : "inactive"}>
                    <td>
                      <span className="who-cell">
                        <span className="ava s">{s.name.slice(0, 1)}</span>
                        {s.name}
                        {s.id === me.id && <small className="muted">（我）</small>}
                      </span>
                    </td>
                    <td className="muted">{s.username}</td>
                    {showSso && <td>{s.sso_subject ?? <span className="muted">未绑定</span>}</td>}
                    <td><span className={`role ${s.role}`}>{ROLE_LABEL[s.role]}</span></td>
                    <td>{s.team?.name ?? <span className="muted">不分组</span>}</td>
                    <td>
                      {s.email ||
                        (accounts.find((a) => a.staff_id === s.id)?.email ? (
                          <span className="muted" title="来自绑定的公司账号">{accounts.find((a) => a.staff_id === s.id)!.email}</span>
                        ) : s.active && s.role !== "developer" ? (
                          <span className="warn-text" title="没有邮箱提不了 EP，只能复制后手工提">未填，提不了 EP</span>
                        ) : (
                          <span className="muted">未填</span>
                        ))}
                    </td>
                    <td><StatusCell s={s} pwOn={pwOn} /></td>
                    <td className="row-actions">
                      <button
                        className="link"
                        onClick={() => {
                          setAdding(null);
                          setEditing({
                            id: s.id,
                            active: s.active,
                            sso: s.sso_subject ?? "",
                            draft: { name: s.name, username: s.username, password: "", role: s.role, team_id: s.team?.id ?? "", sso: s.sso_subject ?? "", email: s.email ?? "" },
                          });
                        }}
                      >
                        编辑
                      </button>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </div>
      <div className="card">
        <div className="card-head">
          <div>
            <h3>组长和运维搭档</h3>
            <p className="sub">
              组里的工单超时了提醒组长；没设组长的组提醒管理员。组长能看、能改、能转交本组所有工单。
              <br />
              「是谁的运维」：这个组是哪个组的运维（如 BI 运维是 BI 组的运维）。它共用那个组的发送号回复；那个组的群里，AI 判断一轮问题是部署、升级、服务器、宕机这类运维的事，就分给这个组，两边都要就两人一起处理。
              运维组的组长是所有群默认的运维负责人，他不在线时给同组在线的人。
            </p>
          </div>
        </div>
        <div className="table-wrap">
          <table className="t">
            <thead>
              <tr>
                <th>分组</th>
                <th>组长</th>
                <th>是谁的运维</th>
              </tr>
            </thead>
            <tbody>
              {workTeams.map((t) => (
                <tr key={t.id}>
                  <td>{t.name}</td>
                  <td>
                    <select
                      value={t.lead_id ?? ""}
                      disabled={busy}
                      onChange={(e) => {
                        const id = e.target.value || null;
                        const who = staff.find((s) => s.id === id);
                        run(() => setTeamLead(t.id, id), id ? `${t.name}的组长设为${who?.name ?? ""}` : `${t.name}不设组长，超时提醒管理员`);
                      }}
                    >
                      <option value="">不设（提醒管理员）</option>
                      {staff
                        .filter((s) => s.active && s.role !== "developer" && (s.team?.id === t.id || s.id === t.lead_id))
                        .map((s) => (
                          <option key={s.id} value={s.id}>{s.name}</option>
                        ))}
                    </select>
                  </td>
                  <td>
                    {workTeams.some((x) => x.ops_for_team_id === t.id) ? (
                      <span className="sub">
                        {workTeams.filter((x) => x.ops_for_team_id === t.id).map((x) => x.name).join("、")} 是它的运维，共用它的发送号
                      </span>
                    ) : (
                    <select
                      aria-label={`${t.name}是谁的运维`}
                      value={t.ops_for_team_id ?? ""}
                      disabled={busy}
                      title="选了以后，这个组的人回复用那个组的发送号，那个组的群里运维的问题分给这个组"
                      onChange={(e) => {
                        const id = e.target.value || null;
                        const of = teams.find((x) => x.id === id);
                        run(
                          () => setTeamOpsFor(t.id, id),
                          id ? `${t.name}设为${of?.name ?? ""}的运维：共用它的发送号，运维的问题分给${t.name}` : `${t.name}不再是别的组的运维`,
                        );
                      }}
                    >
                      <option value="">不是</option>
                      {workTeams
                        .filter((x) => x.id !== t.id && !x.ops_for_team_id)
                        .map((x) => (
                          <option key={x.id} value={x.id}>{x.name}的运维</option>
                        ))}
                    </select>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}

function when(iso: string | null) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString("zh-CN", { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

/** 用网易账号登录过、但还没对上工作台成员的公司账号，管理员选成员绑定。 */
function PendingAccounts({ accounts, freeStaff, busy, run }: {
  accounts: SsoAccount[];
  freeStaff: Staff[];
  busy: boolean;
  run: (fn: () => Promise<unknown>, done: string) => Promise<boolean>;
}) {
  const [pick, setPick] = useState<Record<string, string>>({});
  const chosen = (a: SsoAccount) => pick[a.subject] ?? a.suggested_staff_id ?? "";
  return (
    <div className="card sso-pending">
      <div className="card-head">
        <div>
          <h3>等待绑定的公司账号 {accounts.length} 个</h3>
          <p className="sub">这些人用网易账号登录过，但没对上工作台成员。是已有成员就选好点「绑定」；是新同事就点「新建成员」，会用公司登记的姓名建一个普通技术支持账号（不分组、不分群）。之后对方再点一次「用网易账号登录」就能进来。</p>
        </div>
      </div>
      <div className="table-wrap">
        <table className="t">
          <thead>
            <tr>
              <th>公司账号</th>
              <th>公司登记的姓名</th>
              <th>最近登录</th>
              <th>是哪位成员</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {accounts.map((a) => {
              const staffId = chosen(a);
              const name = freeStaff.find((s) => s.id === staffId)?.name;
              return (
                <tr key={a.subject}>
                  <td>
                    <b>{a.subject}</b>
                    {a.email && <small className="muted sso-email">{a.email}</small>}
                  </td>
                  <td>{a.fullname ?? <span className="muted">没取到</span>}</td>
                  <td className="muted">{when(a.last_login_at)}</td>
                  <td>
                    <select value={staffId} onChange={(e) => setPick({ ...pick, [a.subject]: e.target.value })}>
                      <option value="">选择成员…</option>
                      {freeStaff.map((s) => (
                        <option key={s.id} value={s.id}>
                          {s.name}（{s.username}）{s.id === a.suggested_staff_id ? " · 姓名一样" : ""}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td className="row-actions">
                    <button className="primary" disabled={busy || !staffId} onClick={() => run(() => bindSsoAccount(a.subject, staffId), `已把 ${a.subject} 绑定给${name ?? "这位成员"}`)}>
                      绑定
                    </button>
                    <button disabled={busy || !!staffId} title={staffId ? "已选了成员，点「绑定」" : undefined} onClick={() => run(() => createStaffForSsoAccount(a.subject), `已新建成员「${a.fullname ?? a.subject}」，记得在成员列表里给他分组`)}>
                      新建成员
                    </button>
                    <button className="link" disabled={busy} onClick={() => run(() => dismissSsoAccount(a.subject), `已忽略 ${a.subject}`)}>
                      忽略
                    </button>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}
