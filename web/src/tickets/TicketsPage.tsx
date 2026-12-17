// 工单页：左边列表（我的 / 本组 / 待分配 / 全部），右边详情、跟进、提到 EP、结案；「EP 历史」查 EP 里以前的工单
import { useCallback, useEffect, useRef, useState } from "react";
import { fetchTeams, fetchUpdates, type Channel, type Staff, type Team } from "../api";
import { fetchTicket, fetchTickets, fetchTicketSummary, ATTENTION_LABEL, type TicketBrief, type TicketDetail, type TicketList, type TicketState, type TicketView } from "./api";
import TicketDetailView from "./TicketDetail";
import TicketDialog from "./TicketDialog";
import EpHistory from "../portal/ep/EpHistory";
import { fetchUpgradeAccess } from "../upgrades/api";
import { PriorityTag, SlaChip, StatusChip, fmtTime } from "./parts";
import "./tickets.css";

interface Props {
  me: Staff;
  notify: (text: string) => void;
  /** 要打开的工单（从会话页、通知点进来）；key 变了就重新打开 */
  open: { id: string; key: number } | null;
  /** 跳回聊天；reply 是 AI 写好的回复，放进输入框 */
  onOpenChat: (channel: Channel, groupId: string, reply?: string) => void;
  /** 工单有变化，刷新导航上的红点 */
  onChanged: () => void;
}

const VIEWS: { key: TicketView; label: string; admin?: boolean }[] = [
  { key: "mine", label: "我的" },
  { key: "team", label: "本组" },
  { key: "unassigned", label: "待分配" },
  { key: "all", label: "全部", admin: true },
];

export default function TicketsPage({ me, notify, open, onOpenChat, onChanged }: Props) {
  const admin = me.role === "admin";
  const [view, setView] = useState<TicketView>("mine");
  const [state, setState] = useState<TicketState>("open");
  const [q, setQ] = useState("");
  // 管理员在「全部」「待分配」里按组筛：组 id，"none" 是没分组的，空是所有组
  const [team, setTeam] = useState("");
  const [teams, setTeams] = useState<Team[]>([]);
  useEffect(() => {
    if (admin) fetchTeams().then((t) => setTeams(t.filter((x) => !x.is_dev))).catch(() => setTeams([]));
  }, [admin]);
  const teamFilter = admin && (view === "all" || view === "unassigned") ? team : "";

  // 自己手上没有要处理的、只有管的组里超时的：打开时停在能看到那些超时单的页签，不让人点进来对着空的「我的」
  const picked = useRef(false);
  useEffect(() => {
    fetchTicketSummary()
      .then((s) => {
        if (!picked.current && s.attention === 0 && s.team_overdue > 0 && s.overdue_view) setView(s.overdue_view);
      })
      .catch(() => {});
  }, []);
  const [list, setList] = useState<TicketList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<string | null>(null);
  const [detail, setDetail] = useState<TicketDetail | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);
  const [ep, setEp] = useState(false);
  const [epPreset, setEpPreset] = useState<{ q: string; key: number } | null>(null);
  // BI 组、BI 运维组（和管理员）能从工单直接给客户提升级（会话没接进工作台的客户也能提）
  const [canUpgrade, setCanUpgrade] = useState(false);
  useEffect(() => {
    fetchUpgradeAccess()
      .then((a) => setCanUpgrade(a.allowed))
      .catch(() => setCanUpgrade(false));
  }, []);

  const load = useCallback(() => {
    fetchTickets({ view, state, q: q.trim() || undefined, team: teamFilter || undefined, limit: 200 })
      .then((l) => {
        setList(l);
        setError(null);
      })
      .catch((e: Error) => setError(e.message));
  }, [view, state, q, teamFilter]);

  useEffect(() => {
    const t = setTimeout(load, q ? 250 : 0); // 搜索时等打完字再查
    return () => clearTimeout(t);
  }, [load, q]);

  // 列表上现在选中的是哪张：切得快时前一张的详情、报错、保存结果晚到，对不上就丢掉，免得右边显示、跟进写到上一张
  const current = useRef(selected);
  current.current = selected;
  const loadDetail = useCallback((id: string) => {
    fetchTicket(id)
      .then((d) => {
        if (current.current !== id) return;
        setDetail(d);
        setDetailError(null);
      })
      .catch((e: Error) => current.current === id && setDetailError(e.message));
  }, []);

  useEffect(() => {
    setDetail(null);
    setDetailError(null);
    if (selected) loadDetail(selected);
  }, [selected, loadDetail]);

  // 从别处点进来：打开那张工单
  useEffect(() => {
    if (open) {
      setEp(false);
      setSelected(open.id);
    }
  }, [open]);

  // 每 2 秒问一次后台有没有变化（新工单、别人跟进、时限变化），有就刷新列表和当前工单
  const latest = useRef({ load, selected, loadDetail });
  latest.current = { load, selected, loadDetail };
  useEffect(() => {
    let version: string | null = null;
    let stopped = false;
    const check = () => {
      if (stopped || document.hidden) return;
      fetchUpdates()
        .then(({ version: v }) => {
          if (stopped) return;
          if (version !== null && v !== version) {
            latest.current.load();
            if (latest.current.selected) latest.current.loadDetail(latest.current.selected);
          }
          version = v;
        })
        .catch(() => {});
    };
    check();
    const t = setInterval(check, 2_000);
    // 剩余时间每分钟会变，列表也定时刷新
    const t2 = setInterval(() => latest.current.load(), 60_000);
    document.addEventListener("visibilitychange", check);
    return () => {
      stopped = true;
      clearInterval(t);
      clearInterval(t2);
      document.removeEventListener("visibilitychange", check);
    };
  }, []);

  const changed = (d?: TicketDetail) => {
    if (d) {
      if (d.id === current.current) setDetail(d);
    } else if (selected) loadDetail(selected);
    load();
    onChanged();
  };

  const counts = list?.counts;
  const items = list?.items ?? [];

  const tabs = (
    <div className="tabs group-tabs">
      {VIEWS.filter((v) => (admin || !v.admin) && !(v.key === "team" && counts?.team === null)).map((v) => (
        <button
          key={v.key}
          className={!ep && view === v.key ? "on" : ""}
          title={v.key === "team" ? "你所在的组和你当组长的组" : undefined}
          onClick={() => {
            picked.current = true;
            setEp(false);
            setView(v.key);
          }}
        >
          {v.label}
          {counts && counts[v.key] !== null && counts[v.key]! > 0 && <span className="tab-count">{counts[v.key]}</span>}
        </button>
      ))}
      <button className={ep ? "on" : ""} onClick={() => setEp(true)}>EP 历史</button>
    </div>
  );
  if (ep) return <EpHistory tabs={tabs} notify={notify} preset={epPreset} />;

  return (
    <div className={`tk-layout ${selected ? "has-target" : ""}`}>
      <div className="tk-list">
        {tabs}
        <div className="tk-list-tools">
          <input className="group-search" placeholder="搜编号、标题、客户、EP 单号" value={q} onChange={(e) => setQ(e.target.value)} />
          <button className="tk-btn primary" onClick={() => setCreating(true)}>新建工单</button>
        </div>
        <div className="tk-state">
          {(["open", "done"] as TicketState[]).map((s) => (
            <button key={s} className={state === s ? "on" : ""} onClick={() => setState(s)}>
              {s === "open" ? "未结" : "已解决 / 关闭"}
            </button>
          ))}
          {admin && (view === "all" || view === "unassigned") && teams.length > 0 && (
            <select className="tk-team-filter" value={team} onChange={(e) => setTeam(e.target.value)} title="按组筛">
              <option value="">所有组</option>
              {teams.map((t) => (
                <option key={t.id} value={t.id}>{t.name}</option>
              ))}
              <option value="none">没分组</option>
            </select>
          )}
          {list && <span className="muted">{list.total} 张</span>}
        </div>
        {error && <p className="error pad">加载失败：{error}</p>}
        {list && items.length === 0 && (
          <p className="empty pad">
            {state === "done"
              ? "还没有结案的工单"
              : view === "mine"
                ? "手上没有未结的工单"
                : view === "unassigned"
                  ? "没有等着分配的工单"
                  : "没有未结的工单"}
          </p>
        )}
        <ul>
          {items.map((t) => (
            <ListItem key={t.id} t={t} on={selected === t.id} me={me} showTeam={view !== "mine" && view !== "team" && !teamFilter} onClick={() => setSelected(t.id)} />
          ))}
        </ul>
        {state === "open" && items.length > 0 && <p className="tk-list-note">快到时限的排在最前面</p>}
      </div>
      <section className="tk-detail">
        {!selected && (
          <div className="empty pad tk-empty">
            <p>在左边选一张工单，看详情、写跟进、提到 EP。</p>
            <p className="muted">会话里点「转工单」，或者 AI 建议卡上「建议建工单」，AI 会先把标题、正文、客户和版本填好。</p>
          </div>
        )}
        {selected && detailError && (
          <p className="error pad">
            加载失败：{detailError}
            <button className="link" onClick={() => setSelected(null)}>返回列表</button>
          </p>
        )}
        {selected && detail?.id !== selected && !detailError && <p className="empty pad">加载中…</p>}
        {detail && detail.id === selected && (
          <TicketDetailView
            key={detail.id}
            t={detail}
            me={me}
            canUpgrade={canUpgrade}
            notify={notify}
            onBack={() => setSelected(null)}
            onChanged={changed}
            onOpenChat={onOpenChat}
            onOpenTicket={setSelected}
            onSearchEp={(q) => {
              setEpPreset({ q, key: Date.now() });
              setEp(true);
            }}
          />
        )}
      </section>
      {creating && (
        <TicketDialog
          me={me}
          source="manual"
          notify={notify}
          onClose={() => setCreating(false)}
          onOpenTicket={(id) => {
            setCreating(false);
            setSelected(id);
          }}
          onDone={({ ticket }) => {
            setCreating(false);
            setSelected(ticket.id);
            load();
            onChanged();
          }}
        />
      )}
    </div>
  );
}

function ListItem({ t, on, me, showTeam, onClick }: { t: TicketBrief; on: boolean; me: Staff; showTeam: boolean; onClick: () => void }) {
  const hot = t.attention.filter((a) => a !== "warning" && a !== "overdue");
  return (
    <li className={`${on ? "on" : ""} ${t.unread ? "unread" : ""}`} onClick={onClick}>
      <div className="tk-li-top">
        <PriorityTag p={t.priority} />
        <span className="tk-li-cust">{[t.customer || t.group_name || "未关联客户", t.product].filter(Boolean).join(" · ")}</span>
        {t.unread && <i className="tk-dot" title="有新动态" />}
        <time>{fmtTime(t.updated_at)}</time>
      </div>
      <div className="tk-li-title">{t.title}</div>
      <div className="tk-li-bottom">
        <StatusChip status={t.status} />
        <SlaChip sla={t.sla} />
        {hot.map((a) => (
          <span key={a} className={`tk-att ${a}`}>{ATTENTION_LABEL[a]}</span>
        ))}
        <span className="tk-li-who">
          {t.assignee ? (t.assignee.id === me.id ? "我负责" : t.assignee.name) : "待分配"}
          {t.is_collaborator && " · 我协作"}
          {showTeam && t.team_name && ` · ${t.team_name}`}
        </span>
      </div>
    </li>
  );
}
