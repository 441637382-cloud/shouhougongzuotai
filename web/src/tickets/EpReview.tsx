import { useEffect, useRef, useState, type ReactNode } from "react";
import { acceptTicket, fetchEpMatches, linkEpMatch, type EpMatch, type EpMatches, type TicketDetail } from "./api";

const keyOf = (m: EpMatch) => `${m.kind}-${m.id}`;
const labelOf = (m: EpMatch) => m.kind === "Feature" ? "需求" : "建议";

export interface EpReviewResult {
  dismissed: string[];
  recheck: (reason?: string, pending?: boolean) => void;
}

/** 先看已有需求。受理权限、缺项和提交结果均不应影响只读查重。 */
export function EpReview({ ticket, onAccepted, onFiled, onClose, notify, renderForm }: {
  ticket: TicketDetail;
  onAccepted: (ticket: TicketDetail) => void;
  onFiled: (ticket: TicketDetail) => void;
  onClose: () => void;
  notify: (text: string) => void;
  renderForm: (review: EpReviewResult) => ReactNode;
}) {
  const [matches, setMatches] = useState<EpMatches | null>(null);
  const [selected, setSelected] = useState<EpMatch | null>(null);
  const [dismissed, setDismissed] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const [attempt, setAttempt] = useState(0);
  const [pending, setPending] = useState(false);
  const [busy, setBusy] = useState(false);
  const locked = useRef(false);
  const active = ticket.status === "doing" && ticket.permissions.can_edit && !ticket.ep_number;
  const unresolved = pending || ["submitting", "unknown", "unverified"].includes(ticket.ep_submit_state ?? "");

  useEffect(() => {
    if (ticket.ep_number) return;
    const controller = new AbortController();
    fetchEpMatches(ticket.id, controller.signal)
      .then((result) => {
        if (!result?.revision || !Array.isArray(result.candidates) || result.candidates.some(
          (m) => !m?.name || !m.id || !["Feature", "Feedback"].includes(m.kind) || !["high", "possible"].includes(m.confidence),
        )) throw new Error("EP 返回的匹配信息不完整");
        if (!controller.signal.aborted) setMatches(result);
      })
      .catch((e: Error) => {
        if (!controller.signal.aborted) setError(`查重失败，请重试。${e.message}`);
      });
    return () => controller.abort();
  }, [ticket.id, ticket.ep_number, attempt]);

  function recheck(reason = "", unknown = false) {
    setMatches(null);
    setSelected(null);
    setDismissed(false);
    setError("");
    setNotice(reason);
    if (unknown) setPending(true);
    setAttempt((n) => n + 1);
  }

  async function save(candidate?: EpMatch) {
    if (locked.current) return;
    locked.current = true;
    setBusy(true);
    setError("");
    try {
      if (!candidate) {
        onAccepted(await acceptTicket(ticket.id));
        notify("已受理，正在重新核对 EP");
        return;
      }
      if (!matches?.revision) throw new Error("请重新查重");
      const result = await linkEpMatch(ticket.id, candidate, matches.revision);
      if (result.id !== ticket.id || result.ep_number !== keyOf(candidate)) throw new Error("返回的关联与选择不一致，请刷新工单核对");
      notify(`已关联 EP ${labelOf(candidate)}，没有新建`);
      onFiled(result);
    } catch (e) {
      setError(`${candidate ? "关联" : "受理"}结果未确认。${(e as Error).message}`);
    } finally {
      locked.current = false;
      setBusy(false);
    }
  }

  const candidates = matches?.candidates ?? [];
  const high = candidates.some((m) => m.confidence === "high");
  const allowNew = active && !unresolved && matches?.complete === true && !high;
  if (allowNew && (!candidates.length || dismissed))
    return renderForm({ dismissed: candidates.map(keyOf), recheck });

  return (
    <div className="dialog-mask" onMouseDown={(e) => !busy && e.target === e.currentTarget && onClose()}>
      <div className="dialog tk-dialog tk-ep tk-review" role="dialog" aria-modal="true" aria-label="核对 EP 需求与建议">
        <h3 tabIndex={-1} autoFocus>核对 EP 需求与建议</h3>
        <section className="tk-review-summary">
          <strong>{ticket.title}</strong>
          <span>{ticket.customer || "客户待补充"} · {ticket.product} / {ticket.module || "模块待补充"} · {ticket.customer_version || "现场版本未填"}</span>
        </section>
        {ticket.ep_number ? <p>已有关联，请回到工单查看。</p> : (
          <>
            {notice && <p className="tk-warn" role="status">{notice}</p>}
            {unresolved && <p className="tk-warn">上次提交结果待核对。请核对同名 EP 建议，不要重复提交。无同名结果或名称变化时，请管理员按提交时间和报告人核对 EP 回执。</p>}
            {!matches && !error && <p role="status">正在查找已有需求与建议…</p>}
            {matches && !matches.complete && (
              <p className="tk-warn" role="alert">查重未完成，暂不能新建。{matches.reason || "请稍后重试。"}</p>
            )}
            {matches?.complete && !candidates.length && <p>本次未找到匹配记录。</p>}
            {candidates.length > 0 && (
              <>
                <p>{high ? "找到高度匹配的记录，请核对后关联，避免重复提交。" : "请核对标题、客户和版本，选择同一事项。"}</p>
                {candidates.map((m) => {
                  const canLink = active && matches?.complete === true && (!unresolved ||
                    (ticket.ep_submit_state !== "submitting" && m.kind === "Feedback" && m.name === ticket.title));
                  return (
                    <section key={keyOf(m)} className="tk-review-item">
                      <div>
                        <b>{labelOf(m)} · {m.confidence === "high" ? "高度匹配" : "待核对"}</b>
                        <span>{m.state_name}</span>
                      </div>
                      <a href={m.url} target="_blank" rel="noreferrer">{m.name} ↗</a>
                      {m.reason && <span>{m.reason}</span>}
                      {canLink && (
                        <label className="tk-check">
                          <input type="radio" name="ep-match" checked={selected === m} disabled={busy} onChange={() => setSelected(m)} />
                          关联这条{labelOf(m)}
                        </label>
                      )}
                    </section>
                  );
                })}
              </>
            )}
            {ticket.status === "new" && <p>待受理。{ticket.permissions.can_accept ? "接单后可关联或提交。" : "请负责人接单后继续。"}</p>}
            {ticket.status !== "new" && !active && <p>请有编辑权限的同事在「处理中」状态操作。</p>}
            {selected && <p>确认后将转为「等研发」，不会创建新建议或通知研发。</p>}
            {error && <p className="error" role="alert">{error}</p>}
          </>
        )}
        <div className="dialog-actions">
          <button disabled={busy} onClick={onClose}>关闭</button>
          {!ticket.ep_number && (matches || error) && <button disabled={busy} onClick={() => recheck()}>重新查重</button>}
          {allowNew && selected && <button disabled={busy} onClick={() => setSelected(null)}>取消选择</button>}
          {allowNew && !selected && <button disabled={busy} onClick={() => setDismissed(true)}>均非同一事项，继续填报</button>}
          {!ticket.ep_number && ticket.status === "new" && ticket.permissions.can_accept && (
            <button className="primary" disabled={busy} onClick={() => save()}>{busy ? "接单中…" : "我来接单"}</button>
          )}
          {active && selected && (
            <button className="primary" disabled={busy} onClick={() => save(selected)}>{busy ? "关联中…" : "确认关联"}</button>
          )}
        </div>
      </div>
    </div>
  );
}
