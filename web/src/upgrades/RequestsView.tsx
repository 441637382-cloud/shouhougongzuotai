// BI运维任务 →「升级申请」页签：技术支持在会话里提的升级，BI 运维在这里批；左边列表，右边详情和审批。
// 会话没接进工作台的客户，在这里点「新建升级申请」直接提（12-15），审批排期一样。
import { useCallback, useEffect, useRef, useState } from "react";
import type { Channel } from "../api";
import UpgradeDetail, { StageChip } from "./UpgradeDetail";
import UpgradeDialog, { upgradeCount } from "./UpgradeDialog";
import { fetchUpgrade, listUpgrades, refreshUpgrade, shortTime, type Upgrade } from "./api";
import "./upgrades.css";

type Scope = "approve" | "mine" | "all";
const SCOPES: [Scope, string][] = [
  ["approve", "待我审批"],
  ["mine", "我提的"],
  ["all", "全部"],
];

const NONE: string[] = [];

const sub = (u: Upgrade) =>
  u.status === "rejected" && u.reject_reason
    ? `已退回：${u.reject_reason}`
    : `${u.current_version || "?"} → ${u.target_version || "?"} · ${u.applicant_name} · ${shortTime(u.created_at)} 提交`;

export default function RequestsView({
  canApprove,
  meName,
  openId,
  onSelect,
  onOpenRecord,
  onOpenChat,
  onCountChanged,
  notify,
}: {
  canApprove: boolean;
  meName: string;
  /** 地址里带的那一条（泡泡里的链接） */
  openId: string | null;
  onSelect: (id: string | null) => void;
  onOpenRecord: (changeId: number) => void;
  onOpenChat: (channel: Channel, groupId: string) => void;
  onCountChanged: () => void;
  notify: (text: string) => void;
}) {
  const [scope, setScope] = useState<Scope>(canApprove ? "approve" : "mine");
  const [items, setItems] = useState<Upgrade[] | null>(null);
  const [error, setError] = useState("");
  const [detail, setDetail] = useState<Upgrade | null>(null);
  const [detailError, setDetailError] = useState("");
  const [editing, setEditing] = useState<Upgrade | null>(null);
  const [creating, setCreating] = useState(false);
  const seq = useRef(0);

  const load = useCallback(() => {
    setError("");
    listUpgrades(scope)
      .then(setItems)
      .catch((e: Error) => {
        setItems([]);
        setError(e.message);
      });
  }, [scope]);
  useEffect(() => {
    setItems(null);
    load();
  }, [load]);

  // 打开一条：先给详情（带经过），已排期的顺手读一次 BI运维任务的最新进度
  useEffect(() => {
    const n = ++seq.current;
    setDetailError("");
    if (!openId) return setDetail(null);
    fetchUpgrade(openId)
      .then(async (u) => {
        if (n !== seq.current) return;
        setDetail(u);
        if (u.status === "approved" && u.change_id && !["已完成", "回滚", "已取消"].includes(u.stage)) {
          const fresh = await refreshUpgrade(u.id)
            .then(() => fetchUpgrade(u.id))
            .catch(() => null);
          if (fresh && n === seq.current) setDetail(fresh);
        }
      })
      .catch((e: Error) => n === seq.current && setDetailError(e.message));
  }, [openId]);

  // 列表里没选时，默认打开第一条
  useEffect(() => {
    if (!openId && items?.length && window.matchMedia("(min-width: 1101px)").matches) onSelect(items[0].id);
  }, [items, openId, onSelect]);

  const changed = (u: Upgrade) => {
    setDetail((d) => (d && d.id === u.id ? { ...u, events: u.events ?? d.events } : d));
    fetchUpgrade(u.id)
      .then((full) => setDetail((d) => (d && d.id === full.id ? full : d)))
      .catch(() => {});
    load();
    onCountChanged();
  };

  return (
    <div className="ug-page">
      <div className="ug-list">
        <div className="ug-list-head">
          <button type="button" className="tk-btn primary dt-tall" onClick={() => setCreating(true)} title="会话没接进工作台的客户，在这里直接提升级">
            ＋ 新建升级申请
          </button>
          <span className="ug-hint">会话没接进来的客户在这里提</span>
        </div>
        <div className="ug-filter" role="tablist" aria-label="看哪些">
          {SCOPES.filter(([s]) => s !== "approve" || canApprove).map(([s, label]) => (
            <button key={s} type="button" role="tab" aria-selected={scope === s} className={scope === s ? "on" : ""} onClick={() => setScope(s)}>
              {label}
            </button>
          ))}
        </div>
        {error && (
          <p role="alert" className="dt-err">
            {error}
          </p>
        )}
        {items === null ? (
          <p className="ug-empty">加载中…</p>
        ) : items.length === 0 ? (
          <p className="ug-empty">
            {scope === "approve"
              ? "现在没有等你审批的升级申请，批过的在「全部」里看"
              : scope === "mine"
                ? "你还没提过升级申请。在会话里点「提交升级」，或点上面「新建升级申请」就能提"
                : "还没有升级申请"}
          </p>
        ) : (
          <ul className="ug-items">
            {items.map((u) => (
              <li key={u.id}>
                <button type="button" className={`ug-item ${u.id === openId ? "on" : ""}`} aria-current={u.id === openId} onClick={() => onSelect(u.id)}>
                  <span className="ug-item-top">
                    <span className="ug-item-t">
                      {u.customer_name} · {u.environment.replace("环境", "")}
                    </span>
                    <StageChip stage={u.stage} />
                  </span>
                  <span className="ug-item-s">{sub(u)}</span>
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>
      <div className="ug-pane">
        {detailError ? (
          <p role="alert" className="dt-err">
            这条申请没打开：{detailError}
          </p>
        ) : detail ? (
          <UpgradeDetail
            u={detail}
            defaultExecutor={meName}
            onChanged={changed}
            onEdit={setEditing}
            onOpenChat={(u) => u.channel && onOpenChat(u.channel, u.group_id)}
            onOpenRecord={onOpenRecord}
            notify={notify}
          />
        ) : (
          <p className="ug-empty">{openId ? "加载中…" : "在左边选一条升级申请"}</p>
        )}
      </div>
      {creating && (
        <UpgradeDialog
          onClose={() => setCreating(false)}
          onDone={(u, all) => {
            setCreating(false);
            load();
            onCountChanged();
            onSelect(u.id);
            notify(`${upgradeCount(all)}${u.approver_name ? `已提交给${u.approver_name}审批` : "已提交给 BI 运维审批"}`);
          }}
        />
      )}
      {editing && (
        <UpgradeDialog
          channel={editing.channel}
          groupId={editing.group_id}
          messageIds={NONE}
          editing={editing}
          onClose={() => setEditing(null)}
          onDone={(u) => {
            setEditing(null);
            changed(u);
            notify(u.status === "pending" ? "已重新提交给运维" : "已保存");
          }}
        />
      )}
    </div>
  );
}
