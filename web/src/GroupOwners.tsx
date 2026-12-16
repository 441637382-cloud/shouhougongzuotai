import { useCallback, useEffect, useState } from "react";
import { CHANNEL_LABEL, fetchGroups, fetchStaff, setGroupOwner, setLineOwner, type Group, type Staff } from "./api";

// 企业微信单聊标出是和哪个号的单聊，免得和同名的群混在一起
const groupLabel = (g: Group) =>
  g.single
    ? `${g.single.contact_name}（单聊 · ${g.single.account_name}）`
    : g.group_name ?? `未命名的群 · ${g.group_id.slice(-4)}`;

/** 团队设置 · 群负责人：每个群指定一个负责人，新会话按负责人分。 */
export default function GroupOwners({ notify }: { notify: (text: string) => void }) {
  const [groups, setGroups] = useState<Group[]>([]);
  const [staff, setStaff] = useState<Staff[]>([]);
  const [search, setSearch] = useState("");
  const [onlyMissing, setOnlyMissing] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(() => {
    Promise.all([fetchGroups("all"), fetchStaff()])
      .then(([g, s]) => {
        setGroups(g);
        setStaff(s);
      })
      .catch((e: Error) => notify(`加载失败：${e.message}`));
  }, [notify]);

  useEffect(() => {
    load();
  }, [load]);

  const change = async (g: Group, ownerId: string) => {
    const key = `${g.channel}:${g.group_id}`;
    setBusy(key);
    try {
      await setGroupOwner(g.channel, g.group_id, ownerId || null);
      const owner = staff.find((s) => s.id === ownerId);
      notify(owner ? `「${groupLabel(g)}」的负责人改为${owner.name}` : `已取消「${groupLabel(g)}」的负责人`);
      load();
    } catch (e) {
      notify(`保存失败：${(e as Error).message}`);
    } finally {
      setBusy(null);
    }
  };

  const changeLine = async (g: Group, line: "bi" | "ed", ownerId: string) => {
    const key = `${g.channel}:${g.group_id}`;
    setBusy(key);
    try {
      await setLineOwner(g.channel, g.group_id, line, ownerId || null);
      const owner = staff.find((s) => s.id === ownerId);
      const label = line === "bi" ? "BI" : "中台";
      notify(owner ? `「${groupLabel(g)}」的${label}负责人改为${owner.name}` : `已取消「${groupLabel(g)}」的${label}负责人，用群负责人`);
      load();
    } catch (e) {
      notify(`保存失败：${(e as Error).message}`);
    } finally {
      setBusy(null);
    }
  };

  const active = staff.filter((s) => s.active && s.role !== "developer"); // 开发不接会话，不当群负责人
  const mixedMissing = groups.filter((g) => g.mixed && (!g.line_owners?.bi || !g.line_owners?.ed)).length;
  const teamOf = (id: string | undefined) => staff.find((s) => s.id === id)?.team?.name;
  const missing = groups.filter((g) => !g.owner).length;
  const shown = groups.filter(
    (g) => (!onlyMissing || !g.owner) && (!search.trim() || groupLabel(g).includes(search.trim())),
  );

  return (
    <div className="card fill">
      <div className="card-head">
        <div>
          <h3>
            群负责人
            {missing > 0 && <span className="missing">{missing} 个群还没有负责人</span>}
            {mixedMissing > 0 && <span className="missing">{mixedMissing} 个混合群没分全 BI / 中台负责人</span>}
          </h3>
          <p className="sub">
            新会话先给负责人；负责人不在线，给同组在线、手上会话最少的人；同组都不在线，还是给负责人。没有负责人的群进「待分配」，由管理员分。
            混合群（BI 和中台都有）可以再分别设 BI、中台负责人：知识库里这个群 BI 的问题给 BI 负责人审核，中台的给中台负责人，没设的给群负责人。
          </p>
        </div>
      </div>
      <div className="owner-filters">
        <input className="group-search" placeholder="搜索群名" value={search} onChange={(e) => setSearch(e.target.value)} />
        <label className="check">
          <input type="checkbox" checked={onlyMissing} onChange={(e) => setOnlyMissing(e.target.checked)} />
          只看没有负责人的
        </label>
      </div>
      <div className="table-wrap">
        <table className="t">
          <thead>
            <tr>
              <th>群</th>
              <th>渠道</th>
              <th>负责人</th>
              <th>所在组</th>
              <th>混合群按产品分</th>
              <th>现在</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((g) => {
              const key = `${g.channel}:${g.group_id}`;
              return (
                <tr key={key} className={g.owner ? "" : "missing-row"}>
                  <td className={`group-cell ${g.group_name ? "" : "muted"}`}>{groupLabel(g)}</td>
                  <td>
                    <span className={`tag ${g.channel}`}>{CHANNEL_LABEL[g.channel]}</span>
                  </td>
                  <td>
                    <select value={g.owner?.id ?? ""} disabled={busy === key} onChange={(e) => change(g, e.target.value)}>
                      <option value="">未指定</option>
                      {active.map((s) => (
                        <option key={s.id} value={s.id}>
                          {s.name}
                          {s.team ? `（${s.team.name}）` : ""}
                        </option>
                      ))}
                    </select>
                  </td>
                  <td>{teamOf(g.owner?.id) ?? <span className="muted">—</span>}</td>
                  <td>
                    {g.mixed ? (
                      <span className="line-owners">
                        {(["bi", "ed"] as const).map((line) => (
                          <label key={line}>
                            <span>{line === "bi" ? "BI" : "中台"}</span>
                            <select
                              value={g.line_owners?.[line]?.id ?? ""}
                              disabled={busy === key}
                              onChange={(e) => changeLine(g, line, e.target.value)}
                            >
                              <option value="">同群负责人</option>
                              {active.map((s) => (
                                <option key={s.id} value={s.id}>
                                  {s.name}
                                  {s.team ? `（${s.team.name}）` : ""}
                                </option>
                              ))}
                            </select>
                          </label>
                        ))}
                      </span>
                    ) : (
                      <span className="muted">—</span>
                    )}
                  </td>
                  <td>
                    {g.conversation_open ? (
                      g.handlers.length ? (
                        <span title={g.handlers.map((h) => `${h.name}${h.team_name ? ` · ${h.team_name}` : ""}`).join("\n")}>
                          {g.handlers.map((h) => h.name).join("、")} 处理中
                        </span>
                      ) : (
                        <span className="warn-text">待分配</span>
                      )
                    ) : (
                      <span className="muted">没有进行中的会话</span>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
        {shown.length === 0 && <p className="empty pad">{groups.length ? "没有符合条件的群" : "还没有群"}</p>}
      </div>
    </div>
  );
}
