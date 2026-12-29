// 工单详情：状态和时限、下一步该做什么、问题描述、来源聊天、EP、结案方案、处理记录
import { useEffect, useMemo, useRef, useState } from "react";
import { attachmentUrl, CHANNEL_LABEL, type Channel, type Staff } from "../api";
import CopyButton from "../CopyButton";
import { useImageViewer } from "../ImageViewer";
import {
  acceptTicket,
  addCollaborator,
  addTicketAttachments,
  CLOSE_LABEL,
  commentTicket,
  editTicket,
  fetchTicketOptions,
  isOpen,
  KIND_LABEL,
  removeCollaborator,
  removeTicketAttachment,
  notifyRd,
  replyDraft,
  setTicketStatus,
  solutionDraft,
  solveTicket,
  SOURCE_LABEL,
  transferTicket,
  type TicketDetail,
  type TicketEdit,
  type TicketEvent,
  type TicketOptions,
} from "./api";
import { FileChips, PASTE_HINT, useDropFiles, usePasteFiles, useTicketUpload } from "./files";
import { BodyText, EpDialog, fmtTime, limitTip, missingSections, PriorityTag, RdInput, SlaChip, StaffPicker, StatusChip } from "./parts";
import UpgradeDialog, { upgradeCount } from "../upgrades/UpgradeDialog";

interface Props {
  t: TicketDetail;
  me: Staff;
  /** 能提升级（BI 组、BI 运维组、管理员）：「…」里有「提交升级」 */
  canUpgrade?: boolean;
  notify: (text: string) => void;
  onBack: () => void;
  onChanged: (d?: TicketDetail) => void;
  onOpenChat: (channel: Channel, groupId: string, reply?: string) => void;
  onOpenTicket: (id: string) => void;
  /** 拿标题去查 EP 里以前的工单 */
  onSearchEp: (q: string) => void;
}

/** 需要写一句原因的流转 */
type Ask =
  | { kind: "wait_customer" }
  | { kind: "back_from_rd" }
  | { kind: "reopen" }
  | { kind: "cancel" }
  | null;

const CANDIDATE_LABEL: Record<string, string> = {
  pending: "已进知识库，等同事审核",
  approved: "已收录为知识",
  not_general: "AI 判断不通用，没进知识库（可在知识库改为收录）",
  rejected: "知识审核没通过",
  proposed: "已进知识库",
};

export default function TicketDetailView({ t, me, canUpgrade, notify, onBack, onChanged, onOpenChat, onOpenTicket, onSearchEp }: Props) {
  const [busy, setBusy] = useState(false);
  // 从工单给客户提升级：不经会话直接提，带上客户和工单号（12-15）
  const [upgrading, setUpgrading] = useState(false);
  // 工单里的截图：点开在当前页面的浮窗里看，可以左右切换
  const viewImage = useImageViewer();
  const ticketImages = t.attachments
    .filter((a) => a.mime.startsWith("image/"))
    .map((a) => ({ id: a.id, filename: a.file_name }));
  const [ask, setAsk] = useState<Ask>(null);
  const [note, setNote] = useState("");
  const [cancelReason, setCancelReason] = useState<"duplicate" | "mistake">("duplicate");
  const [dupOf, setDupOf] = useState("");
  const [ep, setEp] = useState(false);
  const [solving, setSolving] = useState(false);
  const [picker, setPicker] = useState<null | "transfer" | "collab" | "mention">(null);
  const [transferTo, setTransferTo] = useState<Staff | null>(null);
  const [transferReason, setTransferReason] = useState("");
  const [editing, setEditing] = useState<TicketEdit | null>(null);
  const [options, setOptions] = useState<TicketOptions | null>(null);
  const [comment, setComment] = useState("");
  const [mentions, setMentions] = useState<Staff[]>([]);
  const [more, setMore] = useState(false);
  const [rdEdit, setRdEdit] = useState<string | null>(null);
  const logEnd = useRef<HTMLDivElement>(null);
  const transferBtn = useRef<HTMLButtonElement>(null);
  const collabBtn = useRef<HTMLButtonElement>(null);
  const mentionBtn = useRef<HTMLButtonElement>(null);
  const moreBox = useRef<HTMLSpanElement>(null);
  const togglePicker = (p: "transfer" | "collab" | "mention") => setPicker((cur) => (cur === p ? null : p));

  // 「…」菜单：点菜单外面、按 Esc 都收起
  useEffect(() => {
    if (!more) return;
    const onDown = (e: MouseEvent) => {
      if (!moreBox.current?.contains(e.target as Node)) setMore(false);
    };
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setMore(false);
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [more]);
  const can = t.permissions;
  const open = isOpen(t.status);

  // 补截图或文件：按钮选、拖进来、在详情页任意处粘贴截图（开着弹窗时不管）
  const { uploading, upload } = useTicketUpload(notify, false);
  const addFiles = async (list: File[]) => {
    const done = await upload(list);
    if (done.length) await run(() => addTicketAttachments(t.id, done.map((a) => a.id)), `已补上 ${done.length} 个截图或文件`);
  };
  // 去掉不要的（聊天里自动带进来的也行）：不再列在这里、不随 EP 上传，来源聊天里照样看得到
  const removeFile = (id: string, name: string) =>
    run(() => removeTicketAttachment(t.id, id), `已去掉「${name}」，来源聊天里照样看得到`);
  usePasteFiles(can.can_edit, addFiles, true);
  const drop = useDropFiles((list) => can.can_edit && addFiles(list));

  const sendRd = async () => {
    const to = (rdEdit ?? "").trim();
    if (!to) return;
    setBusy(true);
    try {
      const d = await notifyRd(t.id, to);
      const n = d.notify;
      notify(n?.ok ? `泡泡已通知研发 ${n.to}` : `泡泡通知没发出去：${n?.error ?? "未知原因"}`);
      if (n?.ok) setRdEdit(null);
      onChanged(d);
    } catch (e) {
      notify(`通知失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  useEffect(() => {
    fetchTicketOptions().then(setOptions).catch(() => {});
  }, []);

  const run = async (fn: () => Promise<TicketDetail | void>, done?: string) => {
    setBusy(true);
    try {
      const d = await fn();
      if (done) notify(done);
      setAsk(null);
      setNote("");
      onChanged(d || undefined);
      return true;
    } catch (e) {
      notify(`操作失败：${(e as Error).message}`);
      return false;
    } finally {
      setBusy(false);
    }
  };

  const goReply = async (channel: Channel | null, groupId: string | null) => {
    if (!channel || !groupId) return;
    setBusy(true);
    try {
      const { reply } = await replyDraft(t.id);
      onOpenChat(channel, groupId, reply);
      notify("AI 写好的回复已放进输入框，看过按发送就发出；发完回来点「结案」");
    } catch (e) {
      notify(`AI 没写成回复（${(e as Error).message}），先打开聊天`);
      onOpenChat(channel, groupId);
    } finally {
      setBusy(false);
    }
  };

  const sendComment = async () => {
    const text = comment.trim();
    if (!text) return;
    // 文字里删掉了 @ 的人就不算提到
    const ids = mentions.filter((s) => text.includes(`@${s.name}`)).map((s) => s.id);
    const ok = await run(() => commentTicket(t.id, text, ids));
    if (ok) {
      setComment("");
      setMentions([]);
      setTimeout(() => logEnd.current?.scrollIntoView({ block: "nearest" }), 50);
    }
  };

  const saveEdit = async () => {
    if (!editing) return;
    const diff: TicketEdit = {};
    for (const [k, v] of Object.entries(editing) as [keyof TicketEdit, string][])
      if (v !== (t as unknown as Record<string, string>)[k]) (diff as Record<string, string>)[k] = v;
    if (!Object.keys(diff).length) return setEditing(null);
    const ok = await run(() => editTicket(t.id, diff), "已保存");
    if (ok) setEditing(null);
  };

  const startEdit = () =>
    setEditing({
      title: t.title,
      kind: t.kind,
      priority: t.priority,
      product: t.product,
      module: t.module,
      category: t.category,
      customer: t.customer,
      customer_version: t.customer_version,
      environment: t.environment,
      body: t.body,
    });

  // ---------- 下一步：按状态给出主要动作 ----------
  const flow: JSX.Element[] = [];
  const btn = (key: string, label: string, onClick: () => void, primary = false, title?: string, disabled = false) =>
    flow.push(
      <button key={key} className={`tk-btn ${primary ? "primary" : ""}`} disabled={busy || disabled} title={title} onClick={onClick}>
        {label}
      </button>,
    );
  const hasGroup = !!t.channel && !!t.group_id;
  if (t.status === "new" && can.can_accept)
    btn("accept", t.assignee ? "接单" : "我来接", () => run(() => acceptTicket(t.id), "已接单，开始计时给客户答复"), true);
  const suggestion = t.kind === "suggestion";
  const epLinkText = t.ep_number?.startsWith("Feature-") ? "查看 EP 需求"
    : /^(Advise|Feedback)-/.test(t.ep_number ?? "") ? "查看 EP 建议" : t.ep_number;
  if (suggestion && t.status === "new" && !t.ep_number && (can.can_edit || can.can_accept))
    btn("ep", "查重 EP", () => setEp(true));
  if (can.can_edit) {
    if (t.status === "doing") {
      if (suggestion && !t.ep_number) btn("ep", t.ep_submit_state === "unknown" ? "核对 EP 建议" : "关联或提交 EP", () => setEp(true), true);
      if (!suggestion && (t.kind !== "follow_up" || t.ep_number)) btn("ep", t.ep_number ? "改 EP 单号" : "提到 EP", () => setEp(true), !t.ep_number);
      btn("wait_customer", "要客户补信息", () => setAsk({ kind: "wait_customer" }), false, "等客户期间暂停计时，客户在群里回了会自动提醒你");
      btn("to_reply", "已查清，待回复客户", () => run(() => setTicketStatus(t.id, { to: "to_reply" })));
      if (t.kind === "follow_up" && !t.ep_number) btn("ep", "提到 EP", () => setEp(true), false, "要研发处理的问题，按规范提到 EP");
    }
    if (t.status === "wait_customer") btn("resume", "客户补充了，继续处理", () => run(() => setTicketStatus(t.id, { to: "doing" })), true);
    if (t.status === "wait_rd") {
      btn("rd_done", "研发已解决", () => run(() => setTicketStatus(t.id, { to: "to_reply" }), "记得回复客户，回复后再结案"), true);
      btn("rd_back", "研发退回、要补信息", () => setAsk({ kind: "back_from_rd" }));
      if (!suggestion) btn("ep", "改 EP 单号", () => setEp(true));
    }
    if (t.status === "to_reply")
      btn("reply", "去回复客户", () => goReply(t.channel, t.group_id), true, hasGroup ? "AI 根据处理记录写一段回复，放进聊天输入框" : "这张工单没关联群", !hasGroup);
    if (open && t.status !== "new") btn("solve", "结案", () => setSolving(true));
    if (t.status === "solved") {
      btn("reopen", "重新打开", () => setAsk({ kind: "reopen" }));
      btn("close", "关闭", () => run(() => setTicketStatus(t.id, { to: "closed", close_reason: "manual" }), "已关闭"));
    }
    if (t.status === "closed") btn("reopen", "重新打开", () => setAsk({ kind: "reopen" }));
  }

  const askSubmit = () => {
    if (!ask) return;
    if (ask.kind === "wait_customer")
      return run(() => setTicketStatus(t.id, { to: "wait_customer", note }), "已暂停计时，客户回了会提醒你");
    if (ask.kind === "back_from_rd" || ask.kind === "reopen") return run(() => setTicketStatus(t.id, { to: "doing", note }));
    if (ask.kind === "cancel")
      return run(
        () =>
          setTicketStatus(t.id, {
            to: "closed",
            close_reason: cancelReason,
            note,
            ...(cancelReason === "duplicate" && dupOf.trim() ? { merged_into: dupOf.trim() } : {}),
          }),
        "工单已取消",
      );
  };

  const askLabel = ask && {
    wait_customer: { title: "要客户补什么？", ph: "如：报错时间、完整截图、浏览器版本（会写进处理记录）", ok: "暂停计时，等客户" },
    back_from_rd: { title: "研发退回的原因、要补什么？", ph: "如：研发要客户的服务日志", ok: "回到处理中" },
    reopen: { title: "为什么重新打开？", ph: "如：客户说升级后还是报错", ok: "重新打开" },
    cancel: { title: "取消这张工单", ph: "补充说明（可不填）", ok: "取消工单" },
  }[ask.kind];

  const missing = useMemo(() => {
    const m = missingSections(t.body);
    if (!t.customer) m.unshift("客户");
    if (!t.customer_version) m.push("客户实际版本");
    return m;
  }, [t.body, t.customer, t.customer_version]);

  return (
    <div className="tk-d">
      <div className="tk-d-head">
        <button className="link back" onClick={onBack}>‹ 工单列表</button>
        <div className="tk-d-title">
          <span className="tk-no">{t.number}</span>
          {editing ? (
            <input className="tk-title-input" value={editing.title ?? ""} maxLength={256} onChange={(e) => setEditing({ ...editing, title: e.target.value })} />
          ) : (
            <h3 className="selectable">{t.title}</h3>
          )}
        </div>
        <p className="tk-d-meta">
          <PriorityTag p={t.priority} />
          <span>{KIND_LABEL[t.kind]}</span>
          {t.product && <span>{[t.product, t.module].filter(Boolean).join(" / ")}</span>}
          {t.customer && <span>{t.customer}{t.customer_version && ` · ${t.customer_version}`}</span>}
          <span>
            负责人 {t.assignee ? (t.assignee.id === me.id ? "我" : t.assignee.name) : "待分配"}
            {t.team_name && <span className="muted">（{t.team_name}）</span>}
          </span>
          {t.collaborators.length > 0 && (
            <span className="tk-collab">
              协作{" "}
              {t.collaborators.map((c) => (
                <span key={c.id} className="tk-person">
                  {c.name}
                  {can.can_edit && (
                    <button className="link" title={`不再请${c.name}协作`} disabled={busy} onClick={() => run(async () => void (await removeCollaborator(t.id, c.id)))}>×</button>
                  )}
                </span>
              ))}
            </span>
          )}
        </p>
      </div>

      <div className="tk-d-bar">
        <StatusChip status={t.status} epStatus={t.ep_status} />
        <SlaChip sla={t.sla} />
        {t.close_reason && <span className="muted">{CLOSE_LABEL[t.close_reason]}</span>}
        {t.merged_into && (
          <span className="muted">
            重复于 <button className="link" onClick={() => onOpenTicket(t.merged_into!.id)}>{t.merged_into.number}</button>
          </span>
        )}
        <div className="tk-d-side">
          {can.can_transfer && open && <button ref={transferBtn} className="tk-btn" disabled={busy} aria-expanded={picker === "transfer"} onClick={() => togglePicker("transfer")}>转交</button>}
          {can.can_edit && open && <button ref={collabBtn} className="tk-btn" disabled={busy} aria-expanded={picker === "collab"} onClick={() => togglePicker("collab")}>加协作人</button>}
          {hasGroup && <button className="tk-btn" onClick={() => onOpenChat(t.channel!, t.group_id!)}>跳回聊天</button>}
          <span ref={moreBox} className="tk-more">
            <button className="tk-btn" aria-expanded={more} onClick={() => setMore((v) => !v)}>…</button>
            {more && (
              <span className="menu" onMouseLeave={() => setMore(false)}>
                <button onClick={() => { setMore(false); onSearchEp(t.title.replace(/【[^】]*】/g, " ").trim() || t.title); }}>查 EP 历史</button>
                {canUpgrade && (!t.product || t.product === "有数BI") && <button onClick={() => { setMore(false); setUpgrading(true); }}>提交升级</button>}
                {can.can_edit && !editing && <button onClick={() => { setMore(false); startEdit(); }}>修改工单内容</button>}
                {can.can_edit && open && <button onClick={() => { setMore(false); setAsk({ kind: "cancel" }); }}>标为重复 / 误建</button>}
              </span>
            )}
          </span>
          {picker === "transfer" && (
            <StaffPicker
              exclude={t.assignee ? [t.assignee.id] : []}
              hint="转给谁负责？对方会在「我的」里看到，时限不重新算。"
              anchor={transferBtn}
              onPick={(s) => {
                setPicker(null);
                setTransferTo(s);
              }}
              onClose={() => setPicker(null)}
            />
          )}
          {picker === "collab" && (
            <StaffPicker
              exclude={[...(t.assignee ? [t.assignee.id] : []), ...t.collaborators.map((c) => c.id)]}
              hint="请谁一起看？负责人不变，对方能看和改这张工单。"
              anchor={collabBtn}
              onPick={(s) => {
                setPicker(null);
                run(() => addCollaborator(t.id, s.id), `已请${s.name}协作`);
              }}
              onClose={() => setPicker(null)}
            />
          )}
        </div>
      </div>

      {flow.length > 0 && <div className="tk-d-flow">{flow}</div>}

      {transferTo && (
        <div className="confirm-send tk-ask">
          <span>转给 {transferTo.name}，原因：</span>
          <input autoFocus value={transferReason} placeholder="必填，如：这个客户一直是他跟的" onChange={(e) => setTransferReason(e.target.value)} />
          <button
            className="primary"
            disabled={busy || !transferReason.trim()}
            onClick={async () => {
              const ok = await run(() => transferTicket(t.id, transferTo.id, transferReason.trim()), `已转给${transferTo.name}`);
              if (ok) {
                setTransferTo(null);
                setTransferReason("");
              }
            }}
          >
            转交
          </button>
          <button disabled={busy} onClick={() => setTransferTo(null)}>取消</button>
        </div>
      )}

      {ask && askLabel && (
        <div className="confirm-send tk-ask">
          <span>{askLabel.title}</span>
          {ask.kind === "cancel" && (
            <>
              <select value={cancelReason} onChange={(e) => setCancelReason(e.target.value as "duplicate" | "mistake")}>
                <option value="duplicate">和别的工单重复</option>
                <option value="mistake">误建</option>
              </select>
              {cancelReason === "duplicate" && (
                <input className="tk-short" value={dupOf} placeholder="重复的工单编号（可不填）" onChange={(e) => setDupOf(e.target.value)} />
              )}
            </>
          )}
          <input autoFocus={ask.kind !== "cancel"} value={note} placeholder={askLabel.ph} onChange={(e) => setNote(e.target.value)} onKeyDown={(e) => e.key === "Enter" && askSubmit()} />
          <button className="primary" disabled={busy || (ask.kind === "wait_customer" && !note.trim())} onClick={askSubmit}>
            {askLabel.ok}
          </button>
          <button disabled={busy} onClick={() => setAsk(null)}>取消</button>
        </div>
      )}

      <div className="tk-d-scroll">
        {editing ? (
          <EditFields e={editing} set={setEditing} options={options} />
        ) : (
          <dl className="tk-info">
            <dt>问题类别</dt>
            <dd>{t.category || <span className="muted">待确认</span>}</dd>
            <dt>环境</dt>
            <dd>{t.environment || "生产"}</dd>
            <dt>客户实际版本</dt>
            <dd>{t.customer_version || <span className="tk-todo">待补充</span>}</dd>
            <dt>来源</dt>
            <dd>
              {SOURCE_LABEL[t.source]} · {t.creator?.name ?? ""} {fmtTime(t.created_at)}
            </dd>
          </dl>
        )}

        <section className="tk-sec">
          <h4>
            问题描述
            {!editing && <CopyButton text={`${t.title}\n\n${t.body}`} label="复制" title="复制标题和正文" />}
          </h4>
          {editing ? (
            <textarea className="tk-body-edit" rows={12} value={editing.body ?? ""} onChange={(e) => setEditing({ ...editing, body: e.target.value })} />
          ) : (
            <BodyText text={t.body} />
          )}
          {!editing && missing.length > 0 && open && (
            <p className="tk-warn">
              还要补：{missing.join("、")}
              {can.can_edit && <button className="link" onClick={startEdit}>去补</button>}
            </p>
          )}
          {editing && (
            <div className="tk-edit-actions">
              <button className="tk-btn primary" disabled={busy || !editing.title?.trim()} onClick={saveEdit}>保存</button>
              <button className="tk-btn" disabled={busy} onClick={() => setEditing(null)}>取消</button>
              <span className="muted">改完点保存才生效</span>
            </div>
          )}
        </section>

        {(t.attachments.length > 0 || can.can_edit) && (
          <section className={`tk-sec tk-attach-sec ${drop.over ? "tk-drop-over" : ""}`} {...drop.handlers}>
            <h4>
              截图和文件
              <span className="muted">{t.attachments.length > 0 ? `${t.attachments.length} 个` : "还没有"}</span>
            </h4>
            {t.attachments.some((a) => a.mime.startsWith("image/")) && (
              <div className="tk-atts">
                {ticketImages.map((a) => (
                  <span key={a.id} className="tk-att">
                    <button type="button" className="tk-att-view" title={`${a.filename}（点击查看大图）`}
                      onClick={() => viewImage(a, ticketImages)}>
                      <img src={attachmentUrl(a.id)} alt={a.filename} />
                    </button>
                    {can.can_edit && (
                      <button type="button" className="tk-att-remove" title="去掉这张（来源聊天里照样看得到）" aria-label={`去掉 ${a.filename}`}
                        disabled={busy} onClick={() => removeFile(a.id, a.filename)}>
                        ×
                      </button>
                    )}
                  </span>
                ))}
              </div>
            )}
            <FileChips
              files={t.attachments.filter((a) => !a.mime.startsWith("image/"))}
              uploading={uploading}
              onPick={can.can_edit ? addFiles : undefined}
              onRemove={can.can_edit && !busy ? (id) => removeFile(id, t.attachments.find((a) => a.id === id)?.file_name ?? "文件") : undefined}
              addLabel="补充截图或文件"
              hint={can.can_edit ? PASTE_HINT : undefined}
            />
          </section>
        )}

        {(t.messages.length > 0 || t.links.length > 0) && (
          <section className="tk-sec">
            <h4>
              来源聊天
              {t.group_name && (
                <span className="muted">
                  {CHANNEL_LABEL[t.channel ?? "wecom"]} · {t.group_name}
                </span>
              )}
            </h4>
            {t.messages.length > 0 && (
              <ul className="tk-msgs">
                {t.messages.map((m) => (
                  <li key={m.id}>
                    <span className="tk-msg-who">{m.sender_name ?? "客户"}</span>
                    <time>{fmtTime(m.sent_at)}</time>
                    <span className="tk-msg-text selectable">{m.content}</span>
                  </li>
                ))}
              </ul>
            )}
            {t.links.length > 0 && (
              <div className="tk-links">
                <b>同一个问题，也挂在这些群：</b>
                {t.links.map((l) => (
                  <span key={l.id} className="tk-link">
                    {l.group_name ?? "未命名的群"}
                    <button className="link" onClick={() => onOpenChat(l.channel, l.group_id)}>打开聊天</button>
                  </span>
                ))}
              </div>
            )}
          </section>
        )}

        {(t.ep_number || t.status === "wait_rd" || t.ep_submit_state === "unknown") && (
          <section className="tk-sec">
            <h4>EP</h4>
            <p className="tk-ep-line">
              {t.ep_url ? (
                <a href={t.ep_url} target="_blank" rel="noreferrer">{epLinkText} ↗</a>
              ) : (
                t.ep_number ?? <span className="muted">单号待核对</span>
              )}
              {t.ep_status && <span className="muted">{t.ep_status}</span>}
              {t.ep_filed_by && <span className="muted">{t.ep_filed_by} {t.ep_filed_at && fmtTime(t.ep_filed_at)} {t.ep_submit_state === "linked" ? "关联" : "提交"}</span>}
            </p>
            {(t.rd_contact || (options?.popo_ready && can.can_edit)) && (
              <div className="tk-rd">
                <span>研发接口人</span>
                {rdEdit === null ? (
                  <>
                    <b>{t.rd_contact ?? "还没填"}</b>
                    {options?.popo_ready && can.can_edit && (
                      <button className="tk-btn" disabled={busy} onClick={() => setRdEdit(t.rd_contact ?? "")}>
                        {t.rd_contact ? "泡泡再通知一次" : "泡泡通知研发"}
                      </button>
                    )}
                  </>
                ) : (
                  <>
                    <RdInput value={rdEdit} onChange={setRdEdit} contacts={options?.rd_contacts ?? []} onEnter={sendRd} autoFocus />
                    <button className="tk-btn primary" disabled={busy || !rdEdit.trim()} onClick={sendRd}>发卡片</button>
                    <button className="tk-btn" disabled={busy} onClick={() => setRdEdit(null)}>取消</button>
                  </>
                )}
              </div>
            )}
            <p className="muted tk-hint">
              {suggestion && t.ep_submit_state === "unverified"
                ? "EP 建议已登记，回读结果有待核对。请打开建议详情确认，避免重复提交。"
                : suggestion && t.ep_submit_state === "unknown"
                ? "提交结果待核对。请点「核对 EP 建议」查看已有记录，避免重复提交。"
                : t.ep_submit_state === "unknown"
                ? "刚才提 EP 时 EP 没及时回话，工作台正在按标题去 EP 核对，对得上的会自动记下单号；同名但客户、模块等对不上的不会自动记，点「提到 EP」再核对一次就能确认。"
                : /^Ticket-\d+$/.test(t.ep_number ?? "")
                  ? "EP 状态每 5 分钟自动同步一次，研发处理完会转成「待回复客户」提醒你。"
                  : "EP 的进度要去 EP 里看。"}
            </p>
          </section>
        )}

        {t.solution && (
          <section className="tk-sec">
            <h4>
              解决方案
              <CopyButton text={t.solution} label="复制" />
            </h4>
            <div className="tk-body selectable">{t.solution}</div>
            <p className="muted tk-hint">
              {t.replied_customer ? "已回复客户" : "结案时还没回复客户"}
              {t.candidate && ` · ${CANDIDATE_LABEL[t.candidate.status] ?? "已进知识库"}`}
            </p>
          </section>
        )}

        <section className="tk-sec">
          <h4>处理记录</h4>
          <ol className="tk-log">
            {t.events.map((e) => (
              <LogItem key={e.id} e={e} />
            ))}
          </ol>
          <div ref={logEnd} />
        </section>
      </div>

      <div className="tk-comment">
        {picker === "mention" && (
          <StaffPicker
            exclude={[me.id]}
            hint="@ 的同事会加为协作人，能看到这张工单"
            anchor={mentionBtn}
            onPick={(s) => {
              setPicker(null);
              setMentions((prev) => (prev.some((x) => x.id === s.id) ? prev : [...prev, s]));
              setComment((c) => `${c}${c && !c.endsWith(" ") ? " " : ""}@${s.name} `);
            }}
            onClose={() => setPicker(null)}
          />
        )}
        <textarea
          rows={2}
          value={comment}
          placeholder="写跟进，或 @ 同事一起看…（Ctrl/⌘+Enter 发出）"
          onChange={(e) => setComment(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
              e.preventDefault();
              sendComment();
            }
          }}
        />
        <div className="tk-comment-bar">
          <button ref={mentionBtn} className="tk-btn" aria-expanded={picker === "mention"} onClick={() => togglePicker("mention")}>@ 同事</button>
          <button className="tk-btn primary" disabled={busy || !comment.trim()} onClick={sendComment}>写跟进</button>
        </div>
      </div>

      {ep && (
        <EpDialog
          ticket={t}
          onAccepted={onChanged}
          notify={notify}
          onClose={() => setEp(false)}
          onEdit={() => {
            setEp(false);
            startEdit();
          }}
          onFiled={(d) => {
            setEp(false);
            onChanged(d);
          }}
        />
      )}
      {solving && (
        <SolveDialog
          t={t}
          notify={notify}
          onClose={() => setSolving(false)}
          onDone={(d) => {
            setSolving(false);
            onChanged(d);
          }}
        />
      )}
      {upgrading && (
        <UpgradeDialog
          seed={{ customer_name: t.customer, customer_quote: `来自工单 ${t.number}：${t.title}` }}
          onClose={() => setUpgrading(false)}
          onDone={(u, all) => {
            setUpgrading(false);
            notify(`${upgradeCount(all)}已提交给${u.approver_name ?? " BI 运维"}审批，进度在「BI运维任务 → 升级申请」里看`);
          }}
        />
      )}
    </div>
  );
}

function LogItem({ e }: { e: TicketEvent }) {
  const sys = e.actor === "系统";
  const cls = e.kind === "comment" ? "comment" : e.kind === "sla_overdue" || e.kind === "rd_notify_failed" ? "bad" : e.kind === "customer_replied" || e.kind === "sla_warning" || e.kind === "ep_stale" ? "hot" : sys ? "sys" : "";
  return (
    <li className={cls}>
      <time>{fmtTime(e.at)}</time>
      {e.kind === "comment" ? (
        <div className="tk-log-comment">
          <b>{e.actor}</b>
          <div className="selectable">{e.text}</div>
        </div>
      ) : (
        <span className="selectable">{e.text}</span>
      )}
    </li>
  );
}

function EditFields({ e, set, options }: { e: TicketEdit; set: (e: TicketEdit) => void; options: TicketOptions | null }) {
  const modules = (options?.modules[e.product ?? ""] ?? []).slice();
  if (e.module && !modules.includes(e.module)) modules.unshift(e.module);
  return (
    <div className="tk-form tk-edit">
      <label>
        类型
        <select value={e.kind} onChange={(x) => set({ ...e, kind: x.target.value as TicketEdit["kind"] })}>
          {(options?.kinds ?? []).map((k) => (
            <option key={k.value} value={k.value}>{k.label}</option>
          ))}
        </select>
      </label>
      <label>
        优先级
        <select value={e.priority} onChange={(x) => set({ ...e, priority: x.target.value as TicketEdit["priority"] })}>
          {(options?.priorities ?? []).map((p) => (
            <option key={p.value} value={p.value} title={limitTip(p)}>{p.label}</option>
          ))}
        </select>
      </label>
      <label>
        产品
        <select value={e.product} onChange={(x) => set({ ...e, product: x.target.value, module: "" })}>
          <option value="">待确认</option>
          {(options?.products ?? []).map((p) => (
            <option key={p} value={p}>{p}</option>
          ))}
        </select>
      </label>
      <label>
        业务模块
        {modules.length ? (
          <select value={e.module} onChange={(x) => set({ ...e, module: x.target.value })}>
            <option value="">待确认</option>
            {modules.map((m) => (
              <option key={m} value={m}>{m}</option>
            ))}
          </select>
        ) : (
          <input value={e.module ?? ""} maxLength={64} onChange={(x) => set({ ...e, module: x.target.value })} />
        )}
      </label>
      <label>
        问题类别
        <select value={e.category} onChange={(x) => set({ ...e, category: x.target.value })}>
          <option value="">待确认</option>
          {(options?.categories ?? []).map((c) => (
            <option key={c} value={c}>{c}</option>
          ))}
        </select>
      </label>
      <label>
        环境
        <select value={e.environment} onChange={(x) => set({ ...e, environment: x.target.value })}>
          {(options?.environments ?? ["生产", "测试"]).map((v) => (
            <option key={v} value={v}>{v}</option>
          ))}
        </select>
      </label>
      <label>
        客户
        <input value={e.customer ?? ""} maxLength={128} onChange={(x) => set({ ...e, customer: x.target.value })} />
      </label>
      <label>
        客户实际版本
        <input value={e.customer_version ?? ""} maxLength={64} onChange={(x) => set({ ...e, customer_version: x.target.value })} />
      </label>
    </div>
  );
}

/** 结案：AI 先根据处理记录写好方案，改一改再结案；方案会进知识库（同事审核后 AI 以后能直接答） */
function SolveDialog({ t, notify, onClose, onDone }: { t: TicketDetail; notify: (s: string) => void; onClose: () => void; onDone: (d: TicketDetail) => void }) {
  const [text, setText] = useState(t.solution ?? "");
  const [loading, setLoading] = useState(!t.solution);
  const [replied, setReplied] = useState(t.status === "to_reply" || t.replied_customer);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (t.solution) return;
    solutionDraft(t.id)
      .then((r) => setText((cur) => cur || r.solution))
      .catch((e: Error) => notify(`AI 没写成方案（${e.message}），请自己写`))
      .finally(() => setLoading(false));
  }, [t.id, t.solution, notify]);

  const submit = async () => {
    setBusy(true);
    try {
      const d = await solveTicket(t.id, text.trim(), replied);
      notify("已结案，方案已交给知识库整理；3 天内客户没再提会自动关闭");
      onDone(d);
    } catch (e) {
      notify(`结案失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="dialog-mask" onMouseDown={(e) => e.target === e.currentTarget && !busy && onClose()}>
      <div className="dialog tk-dialog" role="dialog" aria-label="结案">
        <h3>结案 · {t.number}</h3>
        <label>
          解决方案
          <textarea
            rows={9}
            value={text}
            disabled={loading}
            placeholder={loading ? "AI 正在根据处理记录写方案…" : "问题：…\n原因：…\n处理办法：…\n适用产品和版本：…"}
            onChange={(e) => setText(e.target.value)}
          />
        </label>
        <label className="tk-check">
          <input type="checkbox" checked={replied} onChange={(e) => setReplied(e.target.checked)} />
          已经回复客户了
        </label>
        {!replied && t.channel && <p className="tk-warn">还没回复客户的话，建议先「去回复客户」再结案。</p>}
        <p className="muted tk-hint">方案会整理成一条问答进知识库，同事审核通过后，下次别的客户问到 AI 能直接答。</p>
        <div className="dialog-actions">
          <button disabled={busy} onClick={onClose}>取消</button>
          <button className="primary" disabled={busy || loading || !text.trim()} onClick={submit}>结案</button>
        </div>
      </div>
    </div>
  );
}
