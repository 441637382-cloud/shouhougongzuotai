// 售后任务：左边是我的任务 / 待认领 / 全部任务，右边是详情、认领、转派、完成、阻塞；任务管理员能发布、改、删。
// 数据和规则都在旧运维门户，这里以本人身份读写，和在旧系统里操作一样。
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useVisibleInterval } from "../../visible";
import { fetchPortalMe, isTaskManager, todayBJ, type PortalUser } from "../api";
import PortalGate from "../PortalGate";
import {
  CATEGORY_LABEL,
  STATUS_LABEL,
  fetchTask,
  fetchTaskLogs,
  isClosed,
  listTasks,
  serviceEnded,
  splitList,
  type Task,
  type TaskLog,
} from "./api";
import { Due, StatusChip } from "./parts";
import TaskDetail from "./TaskDetail";
import TaskForm from "./TaskForm";
import "../../tickets/tickets.css";
import "../portal.css";

type View = "mine" | "claim" | "all";
const VIEWS: { key: View; label: string }[] = [
  { key: "mine", label: "我的任务" },
  { key: "claim", label: "待认领" },
  { key: "all", label: "全部任务" },
];
const ALL_STATUS = ["", "published", "in_progress", "blocked", "completed"];
const PAGE = 50;

interface Props {
  notify: (text: string) => void;
  /** 任务有变化，刷新导航上的数字 */
  onChanged: () => void;
}

export default function TasksPage({ notify, onChanged }: Props) {
  const [me, setMe] = useState<PortalUser | null>(null);
  const [gateError, setGateError] = useState<string | null>(null);

  const loadMe = useCallback(() => {
    setGateError(null);
    fetchPortalMe(true)
      .then(setMe)
      .catch((e: Error) => setGateError(e.message));
  }, []);
  useEffect(loadMe, [loadMe]);

  if (!me) return <PortalGate what="售后任务" oldPath="/ops/task-center/mine" error={gateError} onRetry={loadMe} />;
  return <Tasks me={me} notify={notify} onChanged={onChanged} />;
}

function Tasks({ me, notify, onChanged }: { me: PortalUser; notify: (t: string) => void; onChanged: () => void }) {
  const manager = isTaskManager(me);
  const [view, setView] = useState<View>("mine");
  const [closed, setClosed] = useState(false); // 我的任务：看已结束的
  const [status, setStatus] = useState(""); // 全部任务：按状态
  const [category, setCategory] = useState(""); // 全部任务：按类型
  const [q, setQ] = useState("");
  const [items, setItems] = useState<Task[] | null>(null);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [error, setError] = useState<string | null>(null);
  const [counts, setCounts] = useState<{ mine: number; claim: number } | null>(null);
  const [selected, setSelected] = useState<number | null>(null);
  const [detail, setDetail] = useState<{ task: Task; logs: TaskLog[] } | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [form, setForm] = useState<{ task: Task | null } | null>(null);
  const today = todayBJ();

  // 列表：我的、待认领一次取全（人手上的不多），在页面里筛；全部任务按页取，搜客户名交给旧系统
  const load = useCallback(
    (more = false) => {
      const p = more ? page + 1 : 1;
      const req =
        view === "mine"
          ? listTasks({ scope: "mine", page: 1, page_size: 500 })
          : view === "claim"
            ? listTasks({ scope: "claim", page: 1, page_size: 500 })
            : listTasks({ status, category, customer_name: q.trim(), page: p, page_size: PAGE });
      return req
        .then((d) => {
          setItems((prev) => (more && prev ? [...prev, ...(d.items ?? [])] : d.items ?? []));
          setTotal(d.total ?? 0);
          setPage(p);
          setError(null);
        })
        .catch((e: Error) => setError(e.message));
    },
    [view, status, category, q, page],
  );

  const loadCounts = useCallback(() => {
    Promise.all([listTasks({ scope: "mine", page: 1, page_size: 500 }), listTasks({ scope: "claim", page: 1, page_size: 1 })])
      .then(([mine, claim]) => {
        const name = me.name.trim();
        setCounts({
          // 要我做的：负责人是我、还没结束
          mine: (mine.items ?? []).filter((t) => (t.assignee.trim() === name || t.executor.trim() === name) && !isClosed(t, todayBJ())).length,
          claim: claim.total ?? 0,
        });
      })
      .catch(() => {});
  }, [me.name]);

  // 切页签、改筛选时重新取；搜索全部任务时等打完字
  const first = useRef(true);
  useEffect(() => {
    setItems(null);
    const t = setTimeout(() => load(), view === "all" && q && !first.current ? 300 : 0);
    first.current = false;
    return () => clearTimeout(t);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [view, status, category, view === "all" ? q : ""]);
  useEffect(loadCounts, [loadCounts]);

  const loadDetail = useCallback((id: number) => {
    Promise.all([fetchTask(id), fetchTaskLogs(id).catch(() => [] as TaskLog[])])
      .then(([task, logs]) => {
        setDetail({ task, logs: logs ?? [] });
        setDetailError(null);
      })
      .catch((e: Error) => setDetailError(e.message));
  }, []);
  useEffect(() => {
    setDetail(null);
    setDetailError(null);
    if (selected !== null) loadDetail(selected);
  }, [selected, loadDetail]);

  // 别人认领、转派了也要看得到：页面开着时半分钟刷新一次（全部任务翻过页的不动，免得列表跳）
  const latest = useRef({ load, loadCounts, selected, loadDetail, page });
  latest.current = { load, loadCounts, selected, loadDetail, page };
  useVisibleInterval(() => {
    const l = latest.current;
    if (l.page === 1) l.load();
    l.loadCounts();
    if (l.selected !== null) l.loadDetail(l.selected);
  }, 30_000);

  const changed = (msg?: string, removed = false) => {
    if (msg) notify(msg);
    if (removed) setSelected(null);
    else if (selected !== null) loadDetail(selected);
    load();
    loadCounts();
    onChanged();
  };

  const shown = useMemo(() => {
    if (!items) return [];
    if (view === "all") return items;
    const k = q.trim().toLowerCase();
    let xs = items;
    if (view === "mine") xs = xs.filter((t) => isClosed(t, today) === closed);
    if (k)
      xs = xs.filter((t) =>
        [t.customer_name, t.title, t.description, t.project_no, t.project_name, t.assignee, t.product_type, t.task_role, t.created_by].some((v) =>
          (v ?? "").toLowerCase().includes(k),
        ),
      );
    if (view === "mine" && !closed) {
      // 阻塞的、快到期的排前面；客户服务的截止日是服务期，排在后面
      const key = (t: Task) => [t.status === "blocked" ? 0 : t.status === "published" ? 1 : 2, t.category === "customer_service" ? 1 : 0, t.due_at ?? "9999"];
      xs = [...xs].sort((a, b) => {
        const ka = key(a);
        const kb = key(b);
        return (ka[0] as number) - (kb[0] as number) || (ka[1] as number) - (kb[1] as number) || String(ka[2]).localeCompare(String(kb[2]));
      });
    }
    return xs;
  }, [items, view, q, closed, today]);

  const emptyText =
    view === "mine"
      ? q
        ? "没有符合条件的任务"
        : closed
          ? "还没有结束的任务"
          : "手上没有进行中的任务"
      : view === "claim"
        ? q
          ? "没有符合条件的任务"
          : "现在没有等着认领的任务"
        : "没有符合条件的任务";

  return (
    <div className={`tk-layout pt-layout ${selected !== null ? "has-target" : ""}`}>
      <div className="tk-list">
        <div className="tabs group-tabs">
          {VIEWS.map((v) => (
            <button key={v.key} className={view === v.key ? "on" : ""} onClick={() => setView(v.key)}>
              {v.label}
              {v.key !== "all" && counts && counts[v.key] > 0 && <span className="tab-count">{counts[v.key]}</span>}
            </button>
          ))}
        </div>
        <div className="tk-list-tools">
          <input
            className="group-search"
            placeholder={view === "all" ? "搜客户名称" : "搜客户、项目编号、负责人、产品"}
            value={q}
            onChange={(e) => setQ(e.target.value)}
          />
          {view === "all" && (
            <select className="pt-select" value={category} onChange={(e) => setCategory(e.target.value)} aria-label="任务类型">
              <option value="">全部类型</option>
              {Object.entries(CATEGORY_LABEL).map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
          )}
          {manager && (
            <button className="tk-btn primary" onClick={() => setForm({ task: null })}>
              发布任务
            </button>
          )}
        </div>
        <div className="tk-state">
          {view === "mine" &&
            [false, true].map((c) => (
              <button key={String(c)} className={closed === c ? "on" : ""} onClick={() => setClosed(c)}>
                {c ? "已结束" : "未结束"}
              </button>
            ))}
          {view === "all" &&
            ALL_STATUS.map((s) => (
              <button key={s} className={status === s ? "on" : ""} onClick={() => setStatus(s)}>
                {s ? STATUS_LABEL[s] : "全部"}
              </button>
            ))}
          {items && <span className="muted">{view === "all" ? total : shown.length} 条</span>}
        </div>
        {error && (
          <p className="error pad">
            加载失败：{error}
            <button className="link" onClick={() => load()}>
              重试
            </button>
          </p>
        )}
        {!items && !error && <p className="empty pad">加载中…</p>}
        {items && shown.length === 0 && <p className="empty pad">{emptyText}</p>}
        <ul>
          {shown.map((t) => (
            <Item key={t.id} t={t} me={me} today={today} on={selected === t.id} onClick={() => setSelected(t.id)} />
          ))}
          {view === "all" && items && items.length < total && (
            <li className="pt-more-li">
              <button className="tk-btn" onClick={() => load(true)}>
                再加载 {Math.min(PAGE, total - items.length)} 条（共 {total} 条）
              </button>
            </li>
          )}
        </ul>
        {view === "claim" && shown.length > 0 && <p className="tk-list-note">没有指定负责人的任务都在这里，谁先认领归谁</p>}
      </div>
      <section className="tk-detail">
        {selected === null && (
          <div className="empty pad tk-empty">
            <p>在左边选一条任务，看详情、认领、转派、标记完成。</p>
            <p className="muted">任务和分值都记在旧运维门户里，在这里操作和在旧系统里操作是一样的。</p>
          </div>
        )}
        {selected !== null && detailError && (
          <p className="error pad">
            加载失败：{detailError}
            <button className="link" onClick={() => setSelected(null)}>
              返回列表
            </button>
          </p>
        )}
        {selected !== null && !detail && !detailError && <p className="empty pad">加载中…</p>}
        {detail && (
          <TaskDetail
            key={detail.task.id}
            task={detail.task}
            logs={detail.logs}
            me={me}
            today={today}
            onBack={() => setSelected(null)}
            onChanged={changed}
            onEdit={() => setForm({ task: detail.task })}
          />
        )}
      </section>
      {form && (
        <TaskForm
          task={form.task}
          onClose={() => setForm(null)}
          onSaved={(t, msg) => {
            setForm(null);
            if (t) setSelected(t.id);
            changed(msg);
          }}
        />
      )}
    </div>
  );
}

/** 列表里的一条：第一行是看任务最关心的客户、售前/非售前、负责人（泡泡 王松 12-17）；
 *  中间产品、说明；最下面类型、分值、到期（加粗）和任务状态。谁发布的只在详情里看 */
function Item({ t, me, today, on, onClick }: { t: Task; me: PortalUser; today: string; on: boolean; onClick: () => void }) {
  const products = splitList(t.product_type);
  const who = (t.assignee || t.executor).trim();
  const name = me.name.trim();
  const stage = t.customer_stage?.trim();
  // 没人负责的待认领任务，第一行已经写了「待认领」，下面不再重复
  const sameAsOwner = !who && t.status === "published" && !serviceEnded(t, today);
  return (
    <li className={`pt-task-li${on ? " on" : ""}`} onClick={onClick}>
      <div className="tk-li-top">
        <span className="tk-li-cust">{t.customer_name || t.title}</span>
        {stage && <span className={`pt-stage${stage === "售前" ? " pre" : ""}`}>{stage}</span>}
        <span className={`pt-li-owner${who ? "" : " none"}`}>{who ? (who === name ? "我负责" : who) : "待认领"}</span>
      </div>
      <div className="tk-li-title pt-li-sub">
        {[products.join("、"), splitList(t.task_role).join("、")].filter(Boolean).join(" · ")}
        {t.description && <span className="muted"> · {t.description}</span>}
      </div>
      <div className="tk-li-bottom">
        <span className={`pt-tag ${t.category}`}>{CATEGORY_LABEL[t.category] ?? t.category}</span>
        {t.score > 0 && <span className="pt-score">{t.score} 分</span>}
        <Due t={t} today={today} />
        {!sameAsOwner && <StatusChip t={t} today={today} />}
      </div>
    </li>
  );
}
