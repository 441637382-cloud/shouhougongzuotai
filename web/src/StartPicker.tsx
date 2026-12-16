import { useEffect, useState } from "react";
import {
  CHANNEL_LABEL,
  fetchGroupDirectory,
  startConversation,
  takeOverConversation,
  type DirectoryGroup,
  type DirectoryKind,
  type Staff,
} from "./api";

interface Props {
  me: Staff;
  onClose: () => void;
  /** 发起（或打开）后，在会话页打开这个群 */
  onPicked: (g: DirectoryGroup) => void;
  notify: (text: string) => void;
}

const groupLabel = (g: DirectoryGroup) => g.group_name ?? `未命名的群 · ${g.group_id.slice(-4)}`;

function shortDay(iso: string) {
  const d = new Date(iso);
  const hm = d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  return new Date().toDateString() === d.toDateString() ? `今天 ${hm}` : `${d.getMonth() + 1}月${d.getDate()}日`;
}

type Action = "start" | "open" | "take";

/** 这一行能做什么：发起 / 打开 / 接手，别人正在处理的「我来接」（直接接过来，原来的人会收到提醒） */
function actionOf(g: DirectoryGroup, me: Staff): { label: string; act: Action } {
  if (!g.conversation_open) return { label: "发起", act: "start" };
  if (!g.handlers.length) return { label: "接手并发起", act: "start" };
  if (g.handlers.some((h) => h.id === me.id) || me.role === "admin") return { label: "打开", act: "open" };
  return { label: "我来接", act: "take" };
}

const KINDS: { key: DirectoryKind; label: string }[] = [
  { key: "all", label: "全部" },
  { key: "group", label: "工作台里聊过的" },
  { key: "friend", label: "还没聊过的微信好友" },
];

/** 还没在工作台聊过的企业微信好友 */
const isFriend = (g: DirectoryGroup) => !!g.friend_since || (!!g.single && !g.last_message_at);

function addedDay(iso: string | null | undefined) {
  if (!iso) return "";
  const d = new Date(iso);
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return `${sameYear ? "" : `${d.getFullYear()}年`}${d.getMonth() + 1}月${d.getDate()}日加的好友`;
}

/** 单聊、微信好友：是哪家客户、在哪几个群里（好友在客户群里、群对上了客户；或者好友的公司名、备注） */
function whereOf(g: DirectoryGroup): { who: string | null; maybe: boolean; where: string | null; title: string } | null {
  if (!g.single) return null;
  const groups = g.friend_groups ?? [];
  const candidates = g.customer_candidates ?? [];
  const corp = g.single.corp_name;
  const who = g.customer
    ? `客户 ${g.customer}`
    : candidates.length
      ? `可能是 ${candidates.join(" / ")}`
      : corp
        ? `公司 ${corp}`
        : null;
  const where = groups.length ? `在「${groups[0]}」${groups.length > 1 ? `等 ${groups.length} 个群` : ""}` : null;
  if (!who && !where && !isFriend(g)) return null;
  const title = [
    g.customer ? `客户：${g.customer}` : candidates.length ? `像这几家客户：${candidates.join("、")}` : "没对上客户",
    corp ? `公司：${corp}` : null,
    groups.length ? `在这些群里：${groups.join("、")}` : isFriend(g) ? "不在工作台收得到的客户群里" : null,
  ]
    .filter(Boolean)
    .join("\n");
  return { who, maybe: !g.customer && candidates.length > 0, where, title };
}

function statusOf(g: DirectoryGroup, me: Staff): { text: string; tone?: "busy" | "warn" } {
  const hs = g.handlers;
  if (g.conversation_open && hs.length)
    return hs.some((h) => h.id === me.id)
      ? { text: hs.length > 1 ? `我在处理（和${hs.filter((h) => h.id !== me.id).map((h) => h.name).join("、")}一起）` : "我在处理" }
      : { text: `${hs.map((h) => h.name).join("、")} 处理中`, tone: "busy" };
  if (g.conversation_open) return { text: "有会话等着分配", tone: "warn" };
  if (g.ended_at) return { text: `${g.ended_by ? `${g.ended_by} ` : ""}${shortDay(g.ended_at)}结束了会话` };
  if (isFriend(g)) return { text: ["还没聊过", addedDay(g.friend_since)].filter(Boolean).join(" · ") };
  return { text: "还没有过会话" };
}

/** 主动发起会话：在工作台所有的群里搜一个，发起后会话归自己，客户回复也先到自己这里 */
export default function StartPicker({ me, onClose, onPicked, notify }: Props) {
  const [q, setQ] = useState("");
  const [kind, setKind] = useState<DirectoryKind>("all");
  const [rows, setRows] = useState<DirectoryGroup[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    const t = setTimeout(() => {
      fetchGroupDirectory(q.trim(), kind)
        .then((r) => {
          if (!alive) return;
          setRows(r);
          setError(null);
        })
        .catch((e: Error) => alive && setError(e.message));
    }, q ? 250 : 0);
    return () => {
      alive = false;
      clearTimeout(t);
    };
  }, [q, kind]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && !busy && onClose();
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [busy, onClose]);

  const pick = async (g: DirectoryGroup, act: Action) => {
    const k = `${g.channel}:${g.group_id}`;
    setBusy(k);
    try {
      if (act === "start") {
        await startConversation(g.channel, g.group_id);
        notify(
          isFriend(g) && g.single
            ? `已发起会话：${groupLabel(g)}。在下面写好第一句发出，会用企业微信「${g.single.account_name}」发给对方，回复也先到你这里`
            : `已发起会话：${groupLabel(g)}。在下面写好消息发出就行，客户回复也先到你这里`,
        );
      } else if (act === "take") {
        const { previous } = await takeOverConversation(g.channel, g.group_id);
        notify(`已接过来：${groupLabel(g)}${previous ? `。${previous.name} 那边会收到提醒` : ""}`);
      }
      onPicked(g);
    } catch (e) {
      notify(`${act === "take" ? "接手" : "发起"}失败：${(e as Error).message}`);
    } finally {
      setBusy(null);
    }
  };

  return (
    <div className="dialog-mask" onMouseDown={(e) => e.target === e.currentTarget && !busy && onClose()}>
      <div className="dialog start-dialog" role="dialog" aria-label="发起会话">
        <h3>发起会话</h3>
        <p className="hint">
          选一个群或微信好友，主动给客户发消息。发起后这次会话归你跟进，客户回复也先到你这里；聊完照常点「结束会话」。别人正在处理的可以点「我来接」直接接过来，对方会收到提醒。
        </p>
        <div className="tabs group-tabs start-kinds" role="tablist">
          {KINDS.map((k) => (
            <button
              key={k.key}
              role="tab"
              aria-selected={kind === k.key}
              className={kind === k.key ? "on" : ""}
              onClick={() => setKind(k.key)}
            >
              {k.label}
            </button>
          ))}
        </div>
        <input
          className="group-search"
          autoFocus
          placeholder={kind === "group" ? "搜索群名、单聊的客户" : "搜索群名，或微信好友的备注、微信名、公司、客户、所在的群"}
          value={q}
          onChange={(e) => setQ(e.target.value)}
        />
        {error && <p className="error">加载失败：{error}</p>}
        {rows && rows.length === 0 && (
          <p className="empty">{kind === "friend" ? "没有找到这个微信好友" : "没有找到"}</p>
        )}
        <ul className="start-list">
          {rows?.map((g) => {
            const k = `${g.channel}:${g.group_id}`;
            const act = actionOf(g, me);
            const st = statusOf(g, me);
            const friend = isFriend(g);
            const owner = g.owner ? (g.owner.id === me.id ? "负责人是我" : `负责人 ${g.owner.name}`) : "没有负责人";
            // 同一个号里有两个好友叫同一个名字：发送电脑按名字搜分不清，发起了也发不出去
            const blocked = !!g.name_clash && act.act === "start";
            const sub = blocked
              ? { text: "和另一个好友同名，发不了：先在企业微信里改个备注", tone: "warn" as const }
              : st;
            const detail = [friend && !g.owner ? null : owner, sub.text].filter(Boolean).join(" · ");
            const place = whereOf(g);
            return (
              <li key={k}>
                <span className={`g-avatar ${g.channel}`} aria-hidden>
                  {(g.group_name ?? "群").trim().slice(0, 1)}
                </span>
                <div className="sl-main">
                  <div className="sl-top">
                    <span className={`g-name ${g.group_name ? "" : "unnamed"}`}>{groupLabel(g)}</span>
                    <span className={`tag ${g.channel}`}>{CHANNEL_LABEL[g.channel]}</span>
                    {g.single && (
                      <span
                        className="ext single"
                        title={
                          friend
                            ? `「${g.single.account_name}」的${g.single.contact_type === "wecom" ? "企业微信" : "微信"}好友，消息由这个号发出`
                            : `客户和「${g.single.account_name}」的单聊，回复由这个号发出`
                        }
                      >
                        {friend ? "好友" : "单聊"} · {g.single.account_name}
                      </span>
                    )}
                  </div>
                  {place && (
                    <div className="sl-where" title={place.title}>
                      {place.who || place.where ? (
                        <>
                          {place.who && <span className={`cust ${place.maybe ? "maybe" : ""}`}>{place.who}</span>}
                          {place.where && <span>{place.where}</span>}
                        </>
                      ) : (
                        <span className="none">没对上客户，也不在工作台收得到的客户群里</span>
                      )}
                    </div>
                  )}
                  <div className={`sl-sub ${sub.tone ?? ""}`} title={detail}>
                    {detail}
                  </div>
                </div>
                <button
                  className={act.act === "start" ? "primary" : ""}
                  disabled={!!busy || blocked}
                  title={
                    blocked
                      ? "这个号里有两个好友叫同一个名字，发送电脑分不清，先在企业微信里改备注"
                      : act.act === "take"
                        ? `从${(g.handlers.find((h) => h.team_id && h.team_id === me.team?.id) ?? g.handlers[0])?.name ?? "别人"}手里接过这次会话，对方会收到提醒`
                        : undefined
                  }
                  onClick={() => pick(g, act.act)}
                >
                  {busy === k ? "…" : act.label}
                </button>
              </li>
            );
          })}
        </ul>
        <p className="foot">
          群只有工作台收到过消息的（企业微信从 11 月 27 日开始收），还没出现的群有人说过话后就会出现。微信好友是工作台在用的几个企业微信号的全部好友，每 10 分钟同步一次，刚加的搜不到时会现查一次。客户按好友所在的群、公司名对出来。
        </p>
        <div className="dialog-actions">
          <button disabled={!!busy} onClick={onClose}>
            取消
          </button>
        </div>
      </div>
    </div>
  );
}
