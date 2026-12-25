import { useCallback, useEffect, useRef, useState } from "react";
import {
  AUTO_FLAG_LABEL,
  AUTO_REVIEWER,
  CANDIDATE_PAGE_SIZE,
  assignCandidateReviewer,
  candidateAction,
  fetchCandidateCounts,
  fetchCandidates,
  fetchStaff,
  KIND_LABEL,
  type Branch,
  type Candidate,
  type CandidateEdit,
  type CandidateView,
  type KnowledgeKind,
  type Staff,
} from "./api";
import Gaps from "./Gaps";
import BlindReview from "./blind/BlindReview";
import { usePageVisible } from "./visible";
import { fetchMyBlind } from "./blind/api";

type View = CandidateView | "gaps" | "blind";
const VIEWS: { key: View; label: string }[] = [
  { key: "pending", label: "待人工审核" },
  { key: "proposed", label: "观察中" },
  { key: "approved", label: "已收录" },
  { key: "rejected", label: "未通过 / 下架" },
  { key: "skipped", label: "不收录" },
  { key: "gaps", label: "待补知识" },
  { key: "blind", label: "每周盲评" },
];
const KIND_NAME: Record<string, string> = { workbench: "工作台知识", card: "纠错卡", manual: "产品手册", faq: "FAQ", ticket: "历史工单" };
const RETIRER = "AI 自动下架";
const BRANCHES: Branch[] = ["有数", "知数", "数据中台", "通用"];

function when(iso: string | null) {
  if (!iso) return "";
  const d = new Date(iso);
  return `${d.getMonth() + 1}月${d.getDate()}日 ${d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}`;
}

interface CardProps {
  c: Candidate;
  me: string;
  admin: boolean;
  onChanged: () => void;
  notify: (text: string) => void;
}

function syncText(c: Candidate) {
  if (c.status !== "approved") return null;
  if (!c.card_id) return `${c.branch}的纠错卡暂不支持，只在工作台里用`;
  if (c.synced_status === "confirmed") return `已写入售后数字人（${when(c.synced_at)}）`;
  return "工作台已在用，等待写入售后数字人";
}

/** 自动审核的结果：为什么要人看、观察到什么时候、凭什么自动收录 */
function AutoCheck({ c }: { c: Candidate }) {
  const flags = c.auto_flags ?? [];
  const rel = c.auto_related;
  if (c.status === "pending" && c.auto_state === "manual" && (flags.length || c.auto_note))
    return (
      <div className="cand-check warn">
        <div className="cand-check-head">
          <b>请看一眼：</b>
          {flags.map((f) => (
            <span key={f} className="cand-flag">{AUTO_FLAG_LABEL[f] ?? f}</span>
          ))}
        </div>
        {c.auto_note && <p>{c.auto_note}</p>}
        {rel && rel.relation === "conflict" && (
          <details className="cand-related" open>
            <summary>已有的{KIND_NAME[rel.kind] ?? "知识"}：{rel.title}</summary>
            <p>{rel.answer}</p>
          </details>
        )}
      </div>
    );
  if (c.status === "proposed" && c.auto_state === "observing")
    return (
      <div className="cand-check">
        <div className="cand-check-head">
          <b>检查通过，观察中</b>
          <span>{c.auto_due_at ? `${when(c.auto_due_at)} 前` : "回复后两小时内"}客户没再追问或确认解决了，就自动收录</span>
        </div>
        {c.auto_note && <p>AI 检查：{c.auto_note}</p>}
      </div>
    );
  if (c.status === "proposed" && c.auto_state === "unchecked")
    return (
      <div className="cand-check">
        <div className="cand-check-head"><b>AI 还在检查</b><span>稍后自动处理，不用管</span></div>
      </div>
    );
  if (c.status === "approved" && c.auto_state === "auto" && c.auto_note)
    return (
      <div className="cand-check ok">
        <div className="cand-check-head"><b>自动收录的依据</b></div>
        <p>{c.auto_note}</p>
      </div>
    );
  if (c.auto_state === "duplicate" && rel)
    return (
      <div className="cand-check">
        <div className="cand-check-head"><b>和已收录的知识重复</b></div>
        <details className="cand-related">
          <summary>{rel.title}</summary>
          <p>{rel.answer}</p>
        </details>
      </div>
    );
  return null;
}

/** 「转给别人审」：选一位在用的同事，对方泡泡收到提醒 */
function ReviewTransfer({ c, onChanged, notify }: { c: Candidate; onChanged: () => void; notify: (t: string) => void }) {
  const [open, setOpen] = useState(false);
  const [people, setPeople] = useState<Staff[] | null>(null);
  const [pick, setPick] = useState("");
  const [busy, setBusy] = useState(false);

  const start = () => {
    setOpen(true);
    if (people) return;
    fetchStaff()
      .then((all) => setPeople(all.filter((s) => s.active && s.role !== "developer" && s.id !== c.assignee_id)))
      .catch((e) => notify(`没取到同事名单：${(e as Error).message}`));
  };
  const send = async () => {
    const to = people?.find((s) => s.id === pick);
    if (!to) return;
    setBusy(true);
    try {
      await assignCandidateReviewer(c.id, to.id);
      notify(`已转给 ${to.name} 审核，对方会收到泡泡提醒`);
      setOpen(false);
      onChanged();
    } catch (e) {
      notify(`没转成：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  if (!open)
    return (
      <button className="plain" disabled={busy} onClick={start}>
        转给别人审
      </button>
    );
  return (
    <span className="cand-transfer">
      <select value={pick} onChange={(e) => setPick(e.target.value)} aria-label="转给谁审核" disabled={!people}>
        <option value="">{people ? "选一位同事" : "加载中…"}</option>
        {(people ?? []).map((s) => (
          <option key={s.id} value={s.id}>
            {s.name}
            {s.team ? ` · ${s.team.name}` : ""}
            {s.online ? " · 在线" : ""}
          </option>
        ))}
      </select>
      <button className="primary" disabled={busy || !pick} onClick={send}>
        转过去
      </button>
      <button disabled={busy} onClick={() => setOpen(false)}>
        取消
      </button>
    </span>
  );
}

function CandidateCard({ c, me, admin, onChanged, notify }: CardProps) {
  // 审核：分给谁谁审，管理员都能审
  const reviewer = admin || (!!c.assignee && c.assignee === me);
  const own = !reviewer;
  const observing = c.status === "proposed" && (c.auto_state === "observing" || c.auto_state === "unchecked");
  const autoApproved = c.status === "approved" && c.reviewer === AUTO_REVIEWER;
  // 提交后由其他同事审核时改；自己提交的等审核时不能再改
  const editable = ["proposed", "not_general", "declined"].includes(c.status) || (c.status === "pending" && !own);
  const [draft, setDraft] = useState<Required<Omit<CandidateEdit, "note">>>({
    title: c.title,
    question: c.question,
    answer: c.answer,
    branch: c.branch,
    kind: c.kind,
    module: c.module,
  });
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [askRetire, setAskRetire] = useState(false);

  const act = async (action: "confirm" | "decline" | "approve" | "reject" | "retire", done: string) => {
    setBusy(true);
    try {
      await candidateAction(c.id, action, editable ? { ...draft, note } : { note });
      notify(done);
      onChanged();
    } catch (e) {
      notify(`操作失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  const set = <K extends keyof typeof draft>(k: K, v: (typeof draft)[K]) => setDraft((d) => ({ ...d, [k]: v }));
  const filled = !!draft.question.trim() && !!draft.answer.trim();
  const dirty = (Object.keys(draft) as (keyof typeof draft)[]).some((k) => draft[k] !== c[k]);

  return (
    <article className={`cand ${c.status}`}>
      <header className="cand-head">
        {editable ? (
          <>
            <select value={draft.branch} onChange={(e) => set("branch", e.target.value as Branch)} aria-label="适用分支">
              {BRANCHES.map((b) => (
                <option key={b}>{b}</option>
              ))}
            </select>
            <select value={draft.kind} onChange={(e) => set("kind", e.target.value as KnowledgeKind)} aria-label="类型">
              {(Object.keys(KIND_LABEL) as KnowledgeKind[]).map((k) => (
                <option key={k} value={k}>{KIND_LABEL[k]}</option>
              ))}
            </select>
          </>
        ) : (
          <>
            <span className="cand-branch">{c.branch}</span>
            <span className="cand-kind">{KIND_LABEL[c.kind] ?? c.kind}</span>
          </>
        )}
        {c.module && <span className="cand-module">{c.module}</span>}
        {autoApproved && <span className="cand-auto">自动收录</span>}
        <span className="cand-meta">
          {c.author ?? "技术支持"} 回复 · {c.group_name ?? "客户群"} · {when(c.created_at)}
        </span>
      </header>

      <AutoCheck c={c} />
      <div className="cand-body">
        <div className="cand-main">
          <label>
            <span>问题</span>
            {editable ? (
              <input value={draft.question} maxLength={2000} onChange={(e) => set("question", e.target.value)} />
            ) : (
              <p className="cand-q">{c.question}</p>
            )}
          </label>
          <label>
            <span>通用答案{["approved", "retired", "rejected"].includes(c.status) ? "" : observing ? "（自动收录后写入）" : "（审核通过后写入）"}</span>
            {editable ? (
              <textarea
                value={draft.answer}
                maxLength={8000}
                rows={Math.min(10, Math.max(4, Math.ceil(draft.answer.length / 34) + draft.answer.split("\n").length))}
                onChange={(e) => set("answer", e.target.value)}
              />
            ) : (
              <p className="cand-a">{c.answer}</p>
            )}
          </label>
        </div>
        <div className="cand-orig">
          <div>
            <span>客户原话</span>
            <p>{c.customer_question}</p>
          </div>
          <div>
            <span>客户实际收到的回复</span>
            <p>{c.customer_reply}</p>
          </div>
          {c.ai_suggestion && (
            <details>
              <summary>AI 最初的建议</summary>
              <p>{c.ai_suggestion}</p>
            </details>
          )}
        </div>
      </div>

      {c.reason && <p className="cand-reason">AI 的判断：{c.reason}</p>}
      {(c.status === "rejected" || c.status === "retired") && (
        <p className={`cand-reason ${c.updated_by === RETIRER ? "retired-auto" : ""}`}>
          {c.status === "retired" ? (c.updated_by === RETIRER ? "" : "已停用") : `${c.reviewer ?? ""} 审核未通过`}
          {c.status === "retired" && c.updated_by === RETIRER ? c.review_note : c.review_note ? `：${c.review_note}` : ""}
        </p>
      )}

      <footer className="cand-foot">
        {observing && (
          <>
            <button className="primary" disabled={busy || !filled || !dirty} onClick={() => act("confirm", "已保存，客户没再追问就自动收录")}>
              保存修改
            </button>
            <button disabled={busy} onClick={() => act("decline", "好的，这条不收录")}>不收录</button>
            <span className="cand-by">不用确认，到时自动收录{c.confirmed_by ? ` · ${c.confirmed_by} 改过` : ""}</span>
          </>
        )}
        {c.status === "proposed" && !observing && (
          <>
            <button className="primary" disabled={busy || !filled} onClick={() => act("confirm", "已加入候选知识，等审核")}>
              加入候选知识
            </button>
            <button disabled={busy} onClick={() => act("decline", "好的，这条不沉淀")}>不用</button>
          </>
        )}
        {(c.status === "not_general" || c.status === "declined") && (
          <button disabled={busy || !filled} onClick={() => act("confirm", "已改为收录，等审核")}>改为收录</button>
        )}
        {c.status === "pending" && (
          <>
            <input
              className="cand-note"
              placeholder="审核意见（可选）"
              value={note}
              maxLength={1000}
              onChange={(e) => setNote(e.target.value)}
            />
            <button
              className="primary"
              disabled={busy || own || !filled}
              title={own ? `这条分给${c.assignee ?? "管理员"}审核` : undefined}
              onClick={() => act("approve", "审核通过，之后同类问题 AI 会参考这条")}
            >
              审核通过
            </button>
            <button disabled={busy || own} onClick={() => act("reject", "已标为不通过")}>不通过</button>
            {!own && <ReviewTransfer c={c} onChanged={onChanged} notify={notify} />}
            <span className="cand-by">
              {c.confirmed_by ? `${c.confirmed_by} 提交` : `${c.author ?? "技术支持"} 回复`}
              {` · 分给${c.assignee ?? "管理员（群还没有负责人）"}审核`}
              {c.review_assigned_by ? `（${c.review_assigned_by} 转的）` : ""}
            </span>
          </>
        )}
        {c.status === "approved" && (
          <>
            <span className="cand-by">
              {autoApproved ? "AI 自动收录" : `${c.reviewer} 审核通过`} · {when(c.reviewed_at)}
              {c.updated_by && c.updated_by !== c.author ? ` · ${c.updated_by} 改过内容` : ""}
            </span>
            <span className={`cand-sync ${c.synced_status === "confirmed" ? "ok" : ""}`}>{syncText(c)}</span>
            {!reviewer ? null : askRetire ? (
              <span className="cand-confirm">
                停用后 AI 不再参考这条，售后数字人里的卡也会停用
                <button className="danger" disabled={busy} onClick={() => act("retire", "已停用")}>确认停用</button>
                <button disabled={busy} onClick={() => setAskRetire(false)}>取消</button>
              </span>
            ) : (
              <button className="plain" onClick={() => setAskRetire(true)}>停用</button>
            )}
          </>
        )}
      </footer>
    </article>
  );
}

interface Props {
  /** 当前登录的人（显示名） */
  me: string;
  admin: boolean;
  notify: (text: string) => void;
  onCountsChanged: () => void;
}

/** 清单里一行的原因或状态：待审核的显示为什么要人看，其余显示收录、下架、不收录的情况 */
function RowStatus({ c }: { c: Candidate }) {
  if (c.status === "pending") {
    const flags = c.auto_flags ?? [];
    if (!flags.length) return <span className="kn-tag">{c.confirmed_by ? `${c.confirmed_by} 手动加入` : "待审核"}</span>;
    return (
      <span className="kn-tags">
        {flags.map((f) => (
          <span key={f} className="cand-flag">{AUTO_FLAG_LABEL[f] ?? f}</span>
        ))}
      </span>
    );
  }
  if (c.status === "proposed")
    return <span className="kn-tag">{c.auto_state === "observing" && c.auto_due_at ? `观察到 ${when(c.auto_due_at)}` : "观察中"}</span>;
  if (c.status === "approved")
    return c.reviewer === AUTO_REVIEWER ? <span className="cand-auto">自动收录</span> : <span className="kn-tag">{c.reviewer} 审核通过</span>;
  if (c.status === "retired")
    return <span className="kn-tag danger">{c.updated_by === RETIRER ? "自动下架" : "已停用"}</span>;
  if (c.status === "rejected") return <span className="kn-tag">{c.reviewer} 未通过</span>;
  if (c.auto_state === "duplicate") return <span className="kn-tag">和已有知识重复</span>;
  return <span className="kn-tag">{c.status === "declined" ? `${c.confirmed_by ?? ""} 选了不收录` : "AI 判断不通用"}</span>;
}

const BANNER: Partial<Record<View, string>> = {
  pending: "只有 AI 检查拿不准的才放这里，谁回复的谁审（回复的不是技术支持时给群负责人），审的人可以转给别的同事。点一行看详情、审核。",
  proposed: "检查都没问题的先观察：回复后两小时内客户没再追问或确认解决了，就自动收录，不用谁确认。觉得不该收的点「不收录」。",
  approved: "工作台生成建议时会参考这些知识，有数和通用的每天 18:30 写入售后数字人。自动收录的如果之后被同事纠正，会自动下架。",
};

/** 放了多久：不到一天按小时，超过按天 */
function waited(iso: string) {
  const hours = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 3_600_000));
  return hours < 24 ? `${hours} 小时` : `${Math.floor(hours / 24)} 天`;
}

/** 知识库：回复发出后 AI 建议沉淀的问答，大部分检查后自动收录，拿不准的请同事审核，工作台和售后数字人都会用上。 */
export default function KnowledgePage({ me, admin, notify, onCountsChanged }: Props) {
  const [view, setView] = useState<View>("pending");
  const [items, setItems] = useState<Candidate[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [stats, setStats] = useState({ observing: 0, auto: 0, approved: 0 });
  // 待审核积压：超过 20 条或最早一条放了 48 小时以上时，在「待人工审核」上方提醒
  const [backlog, setBacklog] = useState<{ total: number; oldest: string | null } | null>(null);
  const firstCounts = useRef(true);
  const request = useRef(0);
  const [all, setAll] = useState(false);
  const [page, setPage] = useState(0);
  const [inbox, setInbox] = useState<{ direct: number; unassigned: number } | null>(null);
  const [visibleTotal, setVisibleTotal] = useState(0);
  const inInbox = !!inbox && !all;
  const pageTotal = inInbox ? inbox.direct + inbox.unassigned : visibleTotal;
  const offset = view === "pending" ? page * CANDIDATE_PAGE_SIZE : 0;
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [openId, setOpenId] = useState<string | null>(null);
  const opened = items.find((c) => c.id === openId) ?? null;
  // 待人工审核：先只列分给自己审的。自己负责的群里、分给别人审的（只能看不能审）收在下面，点了才列出来
  // 管理员原有查看、审核权限不变。BI 管理员默认从服务端取本线待办，可切到全部。
  const [showOthers, setShowOthers] = useState(false);
  const split = view === "pending" && !admin;
  const others = split ? items.filter((c) => c.assignee !== me) : [];
  const shown = split ? [...items.filter((c) => c.assignee === me), ...(showOthers ? others : [])] : items;

  // 分给我、还没评的盲评条数（打开页面时查一次）
  useEffect(() => {
    fetchMyBlind()
      .then((list) => setCounts((c) => ({ ...c, blind: list.filter((i) => !i.verdict).length })))
      .catch(() => undefined);
  }, [view === "blind"]); // 从盲评页签切走时再数一次

  const load = useCallback(() => {
    if (view === "gaps" || view === "blind") return;
    const id = ++request.current;
    fetchCandidates(view, undefined, all, page)
      .then((r) => {
        if (id !== request.current) return;
        if (view === "pending" && page && !r.length) {
          setPage((n) => n - 1);
          return;
        }
        setItems(r);
        setError(null);
      })
      .catch((e: Error) => { if (id === request.current) setError(e.message); })
      .finally(() => { if (id === request.current) setLoading(false); });
    fetchCandidateCounts()
      .then((c) => {
        if (id !== request.current) return;
        setInbox(c.bi_direct != null && c.bi_unassigned != null
          ? { direct: c.bi_direct, unassigned: c.bi_unassigned } : null);
        setVisibleTotal(c.by_status.pending ?? 0);
        setCounts((old) => ({ ...old, proposed: c.mine, pending: c.pending }));
        setStats({ observing: c.observing ?? 0, auto: c.auto ?? 0, approved: c.by_status.approved ?? 0 });
        setBacklog(c.pending_overdue ? { total: c.pending, oldest: c.pending_oldest_at ?? null } : null);
        // 刚打开时有早期版本等我确认的看「观察中」；没有等我审核的，看已收录
        if (firstCounts.current && c.mine) setView("proposed");
        else if (firstCounts.current && !c.pending && c.bi_direct == null) setView("approved");
        firstCounts.current = false;
      })
      .catch(() => undefined);
  }, [view, all, page]);

  const pageVisible = usePageVisible();
  useEffect(() => {
    setLoading(true);
    setItems([]);
    setError(null);
    load();
    return () => { ++request.current; };
  }, [load]);
  useEffect(() => {
    if (!pageVisible) return; // 标签页切到后台不定时拉（每次要把候选知识逐条判断一遍，占后台）
    const t = setInterval(load, 20_000);
    return () => clearInterval(t);
  }, [load, pageVisible]);

  const switchList = (nextView: View, nextAll = false, nextPage = 0) => {
    firstCounts.current = false;
    if (view === nextView && all === nextAll && page === nextPage) return;
    ++request.current;
    setOpenId(null);
    setItems([]);
    setLoading(true);
    setAll(nextAll);
    setPage(nextPage);
    setView(nextView);
  };

  const tabCounts = all ? { ...counts, pending: visibleTotal } : counts;
  const changed = () => {
    setOpenId(null);
    load();
    onCountsChanged();
  };

  useEffect(() => {
    if (!openId) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpenId(null);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [openId]);

  return (
    <div className="page-panel knowledge-page">
      <div className="tabs group-tabs page-tabs">
        {VIEWS.map((v) => (
          <button key={v.key} className={view === v.key ? "on" : ""} onClick={() => switchList(v.key)}>
            {v.label}
            {!!tabCounts[v.key] && <span className="tab-count">{tabCounts[v.key]}</span>}
          </button>
        ))}
      </div>
      {view === "gaps" ? (
        <Gaps me={me} onOpen={setView} />
      ) : view === "blind" ? (
        <BlindReview />
      ) : (
        <div className="cand-list">
          {view === "pending" && admin && inbox && (
            <div className="kn-scope" role="group" aria-label="待审范围">
              <button aria-pressed={!all} onClick={() => switchList("pending")}>BI 待办</button>
              <button aria-pressed={all} onClick={() => switchList("pending", true)}>全部待审 {visibleTotal}</button>
              {!all && <span>分给我 {inbox.direct} · 待管理员 {inbox.unassigned}</span>}
              {pageTotal > CANDIDATE_PAGE_SIZE && (
                <span className="kn-pager">
                  <button disabled={loading || !page} onClick={() => switchList("pending", all, page - 1)}>上一页</button>
                  <span aria-live="polite">第 {page + 1} / {Math.ceil(pageTotal / CANDIDATE_PAGE_SIZE)} 页</span>
                  <button disabled={loading || offset + CANDIDATE_PAGE_SIZE >= pageTotal}
                    onClick={() => switchList("pending", all, page + 1)}>下一页</button>
                </span>
              )}
            </div>
          )}
          {view === "pending" && backlog && !all && (
            <p className="kn-banner warn" title="约定每条 48 小时内审完、待审核不超过 20 条：审得快，AI 同类问题才能早点答上">
              {inInbox ? "BI 待办" : admin ? "你和待管理员处理的知识" : "分给你的待审核"}
              {backlog.total > 20 ? `共 ${backlog.total} 条，已超过 20 条` : "有超过 48 小时的"}
              {backlog.oldest && `，最早一条已经放了 ${waited(backlog.oldest)}`}，请先审。
            </p>
          )}
          {BANNER[view] && (
            <p className="kn-banner">
              {view === "pending" && inbox
                ? all ? "此处列出你有权查看的全部待审知识，包含其他同事和其他产品线的条目。"
                  : "此处只列 BI 线分给你和尚未分配的知识。其他同事、跨产品线及归属不明的条目可在全部待审中查看。"
                : BANNER[view]}
              {view === "approved" && stats.approved > 0 && (
                <b>
                  {" "}共 {stats.approved} 条，其中 AI 自动收录 {stats.auto} 条。
                </b>
              )}
            </p>
          )}
          {error && <p className="error pad">加载失败：{error}</p>}
          {loading && <p className="empty pad">加载中…</p>}
          {!loading && !error && shown.length === 0 && (
            <p className="empty pad">
              {view === "proposed"
                ? "没有在观察的。改过 AI 建议后发出的回复，AI 觉得通用、检查没问题时会先出现在这里"
                : view === "pending"
                  ? inInbox ? "暂无 BI 待办，可切换到全部待审查看其他条目。" : split && others.length
                    ? "没有分给你审核的"
                    : "没有要人工审核的，AI 拿不准的才会放到这里"
                  : view === "approved"
                    ? "还没有收录的知识"
                    : view === "rejected"
                      ? "没有未通过或停用的"
                      : "没有 AI 判断不收录的"}
            </p>
          )}
          {shown.length > 0 && (
            <div className="kn-table-wrap">
              <table className="t kn-table">
                <thead>
                  <tr>
                    <th className="kn-no">序号</th>
                    <th>问题</th>
                    <th>来源群</th>
                    <th>{view === "pending" ? "需要看的原因" : "状态"}</th>
                    <th>{view === "pending" ? "分给" : "回复人"}</th>
                    <th>时间</th>
                  </tr>
                </thead>
                <tbody>
                  {shown.map((c, i) => (
                    <tr key={c.id} className={`kn-row ${split && c.assignee !== me ? "kn-others" : ""}`} tabIndex={0} onClick={() => setOpenId(c.id)}
                      onKeyDown={(e) => e.key === "Enter" && setOpenId(c.id)}>
                      <td className="kn-no">{offset + i + 1}</td>
                      <td className="kn-q">
                        <span className="cand-branch">{c.branch}</span>
                        <span className="kn-q-text" title={c.question}>{c.question}</span>
                      </td>
                      <td className="kn-group" title={c.group_name ?? undefined}>{c.group_name ?? "—"}</td>
                      <td><RowStatus c={c} /></td>
                      <td>{view === "pending" ? c.assignee ?? <span className="warn-text">待管理员</span> : c.author ?? "—"}</td>
                      <td className="muted">{when(view === "approved" || view === "rejected" ? c.reviewed_at ?? c.created_at : c.created_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
          {!loading && !error && others.length > 0 && (
            <p className="kn-others-toggle">
              <button className="link" onClick={() => setShowOthers((v) => !v)}>
                {showOthers ? "不看分给别人审的" : `另有 ${others.length} 条是你负责的群里、分给别人审的，点开看`}
              </button>
              {showOthers && <span className="muted">（这些只能看，由分给的人审核）</span>}
            </p>
          )}
        </div>
      )}
      {opened && (
        <div className="dialog-mask kn-mask" onMouseDown={(e) => e.target === e.currentTarget && setOpenId(null)}>
          <div className="kn-modal" role="dialog" aria-modal="true" aria-label={`知识详情：${opened.question}`}>
            <div className="kn-modal-head">
              <b>第 {offset + shown.indexOf(opened) + 1} 条 · {VIEWS.find((v) => v.key === view)?.label}</b>
              <button className="kn-close" aria-label="关闭" onClick={() => setOpenId(null)}>×</button>
            </div>
            <CandidateCard key={`${opened.id}:${opened.status}`} c={opened} me={me} admin={admin} onChanged={changed} notify={notify} />
          </div>
        </div>
      )}
    </div>
  );
}
