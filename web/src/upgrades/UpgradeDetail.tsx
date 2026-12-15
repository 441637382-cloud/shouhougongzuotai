// 一条升级申请的详情：进度、申请内容、客户原话、经过；按当前这个人能做的事给按钮
// （BI 运维：通过并排期 / 退回；申请人：修改、撤回、验证通过；会话里还能把给客户的通知放进回复框）。
// 「升级申请」页签右侧和会话里点开的弹窗共用。
import { useEffect, useMemo, useRef, useState } from "react";
import { CHANNEL_LABEL } from "../api";
import PeopleInput from "../portal/PeopleInput";
import { fmtDateTime } from "../portal/api";
import {
  EMPTY_FORM,
  RISK_LABELS,
  datetimeISO,
  datetimeInput,
  fetchSchedule,
  schedulingConflicts,
  splitExecutors,
  type Change,
} from "../portal/changes/api";
import {
  approveUpgrade,
  customerNotice,
  planWindow,
  rejectUpgrade,
  shortTime,
  stageTone,
  verifyUpgrade,
  withdrawUpgrade,
  type Upgrade,
} from "./api";
import "../tickets/tickets.css";
import "../portal/portal.css";
import "../portal/duty/duty.css";
import "./upgrades.css";

const FLOW = ["待审批", "已排期", "执行中", "待验证", "已完成"] as const;

/** 进度条：走到哪一步；退回、暂停、回滚标红 */
function Steps({ u }: { u: Upgrade }) {
  const at: Record<string, number> = { 待审批: 0, 已退回: 0, 待排期: 1, 已排期: 1, 执行中: 2, 暂停: 2, 回滚: 2, 待验证: 3, 已完成: 4 };
  const now = at[u.stage] ?? -1;
  const bad = ["已退回", "待排期", "暂停", "回滚"].includes(u.stage);
  if (now < 0) return null;
  return (
    <ol className="ug-steps" aria-label="升级进度">
      {FLOW.map((s, i) => (
        <li key={s} className={i < now || (i === now && u.stage === "已完成") ? "done" : i === now ? (bad ? "bad" : "now") : ""}>
          {i === now && bad ? u.stage : s}
        </li>
      ))}
    </ol>
  );
}

export function StageChip({ stage, label }: { stage: string; label?: string }) {
  return <span className={`ug-stage ${stageTone(stage)}`}>{label ?? stage}</span>;
}

export default function UpgradeDetail({
  u,
  inChat = false,
  defaultExecutor,
  onChanged,
  onEdit,
  onInsertReply,
  onOpenChat,
  onOpenRecord,
  notify,
}: {
  u: Upgrade;
  /** 在会话里打开：给客户的通知可以放进回复框，不再显示「打开会话」 */
  inChat?: boolean;
  /** 审批时执行人默认填谁（一般是审批人自己） */
  defaultExecutor?: string;
  onChanged: (u: Upgrade) => void;
  onEdit: (u: Upgrade) => void;
  onInsertReply?: (text: string) => void;
  onOpenChat?: (u: Upgrade) => void;
  onOpenRecord?: (changeId: number) => void;
  notify: (text: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const run = async (f: () => Promise<Upgrade>, ok: string) => {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const next = await f();
      onChanged(next);
      notify(ok);
      return next;
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const notice = customerNotice(u);
  const ver = `${u.current_version || "?"} → ${u.target_version || "?"}`;
  const plan = planWindow(u.plan_start, u.plan_end);

  return (
    <div className="ug-detail">
      <div className="ug-d-head">
        <h3>
          {u.customer_name} 有数BI {ver} 升级
        </h3>
        <StageChip stage={u.stage} />
        <span className="ug-d-no">{u.number}</span>
      </div>
      <Steps u={u} />

      {error && (
        <p role="alert" className="dt-err">
          {error}
        </p>
      )}
      {u.status === "rejected" && u.reject_reason && (
        <p className="ug-note bad">
          {u.decided_by_name ?? "运维"}退回：{u.reject_reason}
          {u.can_edit ? "。改好后点「修改后重新提交」。" : ""}
        </p>
      )}
      {u.stage === "待验证" && (
        <p className="ug-note warn">运维已经做完，请和客户一起看一下常用报表和之前反馈的问题，没问题点「验证通过」。</p>
      )}
      {u.sync_error && u.status === "approved" && <p className="ug-note">BI运维任务的进度暂时没读到（{u.sync_error}），稍后会自动再读。</p>}

      <dl className="ug-kv">
        <div>
          <dt>环境</dt>
          <dd>
            {u.environment}
            {u.environment_name && u.environment_name !== u.environment ? ` · ${u.environment_name}` : ""}
            {u.business_line ? ` · ${u.business_line}` : ""}
          </dd>
        </div>
        <div>
          <dt>申请人 / 审批人</dt>
          <dd>
            {u.applicant_name} / {u.decided_by_name ?? u.approver_name ?? "BI 运维组"}
          </dd>
        </div>
        <div className="span2">
          <dt>为什么升、改什么</dt>
          <dd>{u.detail}</dd>
        </div>
        <div>
          <dt>客户希望的时间</dt>
          <dd>{u.expected_time_note || planWindow(u.expected_start, u.expected_end) || "没说"}</dd>
        </div>
        <div>
          <dt>脚本升级 / 风险</dt>
          <dd>
            {u.script_upgrade} / {RISK_LABELS[u.risk_level] ?? u.risk_level}
            {u.risk_control ? `（${u.risk_control}）` : ""}
          </dd>
        </div>
        {plan && (
          <div>
            <dt>计划时间</dt>
            <dd>{plan}</dd>
          </div>
        )}
        {u.executors.length > 0 && (
          <div>
            <dt>执行人</dt>
            <dd>{u.executors.join("、")}</dd>
          </div>
        )}
        <div>
          <dt>来自</dt>
          <dd>
            {!u.channel ? (
              <span className="muted">直接提交（不经会话）</span>
            ) : !inChat && onOpenChat ? (
              <button type="button" className="ug-link" onClick={() => onOpenChat(u)}>
                {u.group_name || u.group_id} ›
              </button>
            ) : (
              u.group_name || u.group_id
            )}
            {u.channel && <span className="muted">（{CHANNEL_LABEL[u.channel]}）</span>}
          </dd>
        </div>
        {u.change_id ? (
          <div>
            <dt>BI运维任务</dt>
            <dd>
              {onOpenRecord ? (
                <button type="button" className="ug-link" onClick={() => onOpenRecord(u.change_id!)}>
                  {u.change_code || `#${u.change_id}`} ›
                </button>
              ) : (
                u.change_code || `#${u.change_id}`
              )}
            </dd>
          </div>
        ) : null}
        <div className="span2">
          <dt>执行方案</dt>
          <dd>
            {u.execute_steps} · 回滚条件：{u.rollback_condition} · {u.rollback_plan} · 验证：{u.verify_method}
          </dd>
        </div>
      </dl>

      {u.customer_quote && (
        <div className="ug-quote">
          <small>{u.channel ? "客户原话" : "客户怎么说的"}</small>
          {u.customer_quote}
        </div>
      )}

      {u.can_approve && <ApproveBox u={u} busy={busy} setBusy={setBusy} defaultExecutor={defaultExecutor} onChanged={onChanged} notify={notify} />}

      {(u.can_edit || u.can_withdraw || u.can_verify || (inChat && notice && onInsertReply)) && (
        <div className="ug-acts">
          {inChat && notice && onInsertReply && (
            <button type="button" className="tk-btn ug-left" disabled={busy} title="写好的话放进回复框，你看过再发" onClick={() => onInsertReply(notice)}>
              把给客户的通知放进回复框
            </button>
          )}
          {u.can_withdraw && (
            <button
              type="button"
              className="tk-btn pt-danger"
              disabled={busy}
              onClick={() => window.confirm("撤回这条升级申请？撤回后运维那边就不用批了。") && run(() => withdrawUpgrade(u.id), "已撤回")}
            >
              撤回
            </button>
          )}
          {u.can_edit && (
            <button type="button" className={`tk-btn ${u.status === "rejected" ? "primary" : ""}`} disabled={busy} onClick={() => onEdit(u)}>
              {u.status === "rejected" ? "修改后重新提交" : "修改"}
            </button>
          )}
          {u.can_verify && <VerifyButton u={u} busy={busy} run={run} />}
        </div>
      )}

      {u.events && u.events.length > 0 && (
        <section aria-label="经过">
          <p className="ug-sub">经过</p>
          <ol className="ug-events">
            {u.events.map((e, i) => (
              <li key={i}>
                <time>{shortTime(e.at)}</time>
                <span>
                  {e.actor_name && <b>{e.actor_name} </b>}
                  {e.text}
                </span>
              </li>
            ))}
          </ol>
        </section>
      )}
      {u.synced_at && u.status === "approved" && <p className="ug-hint">BI运维任务的进度 {fmtDateTime(u.synced_at)} 读过</p>}
    </div>
  );
}

function VerifyButton({ u, busy, run }: { u: Upgrade; busy: boolean; run: (f: () => Promise<Upgrade>, ok: string) => Promise<Upgrade | undefined> }) {
  return (
    <button
      type="button"
      className="tk-btn primary"
      disabled={busy}
      title="和客户一起看过没问题：把 BI运维任务的进度改成已完成"
      onClick={() => window.confirm("和客户一起验证过，没有问题了？确认后这次升级就算完成。") && run(() => verifyUpgrade(u.id, ""), "已验证通过，这次升级完成")}
    >
      验证通过
    </button>
  );
}

/** BI 运维审批：定时间和执行人，看有没有撞车，通过并排期或退回 */
function ApproveBox({
  u,
  busy,
  setBusy,
  defaultExecutor,
  onChanged,
  notify,
}: {
  u: Upgrade;
  busy: boolean;
  setBusy: (v: boolean) => void;
  defaultExecutor?: string;
  onChanged: (u: Upgrade) => void;
  notify: (text: string) => void;
}) {
  const [start, setStart] = useState(() => datetimeInput(u.expected_start));
  const [end, setEnd] = useState(() => datetimeInput(u.expected_end));
  const [executors, setExecutors] = useState(() => u.approver_name || defaultExecutor || "");
  const [note, setNote] = useState("");
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [records, setRecords] = useState<Change[] | null>(null);
  const reasonRef = useRef<HTMLTextAreaElement>(null);

  useEffect(() => {
    let gone = false;
    fetchSchedule()
      .then((d) => !gone && setRecords(d.records))
      .catch(() => !gone && setRecords(null));
    return () => {
      gone = true;
    };
  }, []);
  useEffect(() => {
    if (rejecting) reasonRef.current?.focus();
  }, [rejecting]);

  const s = datetimeISO(start),
    e = datetimeISO(end);
  const names = splitExecutors(executors);
  const conflicts = useMemo(
    () =>
      records && s && e
        ? schedulingConflicts(
            {
              ...EMPTY_FORM,
              customer_name: u.customer_name,
              environment: u.environment,
              environment_instance_id: u.environment_instance_id,
              business_line: u.business_line,
              system_name: u.system_name || "有数BI",
              executors,
              plan_start_time: start,
              plan_end_time: end,
            },
            records,
          )
        : [],
    [records, s, e, executors, u],
  );

  const approve = async () => {
    if (busy) return;
    if (!s || !e) return setError("请填计划开始和结束时间");
    if (Date.parse(e) <= Date.parse(s)) return setError("结束时间要晚于开始时间");
    if (!names.length) return setError("请填执行人");
    setError("");
    setBusy(true);
    try {
      const next = await approveUpgrade(u.id, { plan_start_time: s, plan_end_time: e, executors: names, time_note: note.trim() });
      onChanged(next);
      notify(`已通过并排期，BI运维任务里生成了 ${next.change_code || "一条任务"}，已通知${u.applicant_name}`);
    } catch (err) {
      setError(`没通过成功：${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  };
  const reject = async () => {
    if (busy) return;
    if (!reason.trim()) return setError("请写退回的原因，申请人照着改");
    setError("");
    setBusy(true);
    try {
      onChanged(await rejectUpgrade(u.id, reason.trim()));
      notify(`已退回，已通知${u.applicant_name}`);
    } catch (err) {
      setError(`没退回成功：${(err as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="ug-box" aria-label="审批并排期">
      <h4>
        审批并排期 <span className="ug-tag gray">运维填</span>
      </h4>
      {error && (
        <p role="alert" className="dt-err">
          {error}
        </p>
      )}
      <div className="ug-g3">
        <label className="dt-field">
          <span>计划开始 *</span>
          <input type="datetime-local" value={start} disabled={busy} onChange={(ev) => setStart(ev.target.value)} />
        </label>
        <label className="dt-field">
          <span>计划结束 *</span>
          <input type="datetime-local" value={end} disabled={busy} onChange={(ev) => setEnd(ev.target.value)} />
        </label>
        <div className="dt-field">
          <span>执行人 *</span>
          <PeopleInput multiple ariaLabel="执行人" value={executors} disabled={busy} placeholder="多人用顿号分隔" onChange={setExecutors} />
        </div>
      </div>
      <label className="dt-field">
        <span>时间说明</span>
        <input type="text" value={note} disabled={busy} placeholder="选填，如 客户要求业务低峰期" onChange={(ev) => setNote(ev.target.value)} />
      </label>
      {s && e && records && (
        <p className={`ug-note ${conflicts.length ? "warn" : "ok"}`}>
          {conflicts.length
            ? `这段时间撞上了：${conflicts
                .map(
                  (c) =>
                    `${c.record.customer_name ?? ""} ${planWindow(c.record.plan_start_time, c.record.plan_end_time)}${c.sameEnvironment ? "（同一套环境）" : ""}${c.sharedOwners.length ? `（${c.sharedOwners.join("、")}也在执行）` : ""}`,
                )
                .join("；")}`
            : `这套环境这段时间没有别的任务${names.length ? `；${names.join("、")}这段时间没有其他排期` : ""}`}
        </p>
      )}
      {rejecting ? (
        <div className="ug-reject">
          <label className="dt-field">
            <span>退回原因 *</span>
            <textarea ref={reasonRef} rows={2} value={reason} disabled={busy} placeholder="如 先在测试环境验证" onChange={(ev) => setReason(ev.target.value)} />
          </label>
          <div className="ug-acts">
            <button type="button" className="tk-btn" disabled={busy} onClick={() => setRejecting(false)}>
              取消
            </button>
            <button type="button" className="tk-btn pt-danger" disabled={busy} onClick={reject}>
              {busy ? "退回中…" : "确认退回"}
            </button>
          </div>
        </div>
      ) : (
        <div className="ug-acts">
          <button type="button" className="tk-btn" disabled={busy} onClick={() => setRejecting(true)}>
            退回
          </button>
          <button type="button" className="tk-btn primary" disabled={busy} onClick={approve}>
            {busy ? "正在生成 BI运维任务…" : "通过并排期"}
          </button>
        </div>
      )}
    </section>
  );
}
