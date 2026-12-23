import { useCallback, useEffect, useState } from "react";
import { fetchFeishuChats, fetchSendState, syncFeishuChat, type FeishuChat, type FeishuState } from "./api";

function when(iso: string | null) {
  if (!iso) return "—";
  const d = new Date(iso);
  const time = d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  return new Date().toDateString() === d.toDateString()
    ? time
    : `${d.toLocaleDateString("zh-CN", { month: "numeric", day: "numeric" })} ${time}`;
}

function BotState({ s }: { s: FeishuState | null | undefined }) {
  if (!s?.enabled) return <span className="st muted"><i className="st-dot off" />还没接飞书</span>;
  if (s.ready) return <span className="st"><i className="st-dot online" />在线{s.bot_name ? `（${s.bot_name}）` : ""}</span>;
  return <span className="st warn-text"><i className="st-dot away" />{s.detail || "没连上"}</span>;
}

/** 团队设置 · 飞书群：机器人在不在线、进了哪些群；漏了消息可以手动补拉。 */
export default function FeishuChats({ notify }: { notify: (text: string) => void }) {
  const [bot, setBot] = useState<FeishuState | null | undefined>(undefined);
  const [chats, setChats] = useState<FeishuChat[]>([]);
  const [busy, setBusy] = useState<string | null>(null);
  const [loaded, setLoaded] = useState(false);

  const load = useCallback(() => {
    fetchSendState()
      .then((s) => setBot(s.feishu ?? null))
      .catch(() => setBot(null));
    fetchFeishuChats()
      .then(setChats)
      .catch((e: Error) => notify(`加载飞书群失败：${e.message}`))
      .finally(() => setLoaded(true));
  }, [notify]);

  useEffect(() => {
    load();
    const timer = setInterval(load, 30_000);
    return () => clearInterval(timer);
  }, [load]);

  const sync = async (c: FeishuChat) => {
    setBusy(c.chat_id);
    try {
      const out = await syncFeishuChat(c.chat_id);
      notify(out.created ? `补进来 ${out.created} 条消息` : "没有漏掉的消息");
      load();
    } catch (e) {
      notify(`补拉失败：${(e as Error).message}`);
    } finally {
      setBusy(null);
    }
  };

  const inGroups = chats.filter((c) => c.bot_in);
  const testOnly = bot?.allow_chats?.length ? new Set(bot.allow_chats) : null;

  return (
    <div className="card fill">
      <div className="card-head">
        <div>
          <h3>飞书群</h3>
          <p className="sub">
            把飞书机器人拉进客户群，群里的消息就会进工作台，回复由机器人直接发出，不经过发送电脑。
            拉机器人的人要是我们自己的飞书账号；机器人进群后几分钟内会出现在这里，并自动补进最近 3 天的消息。
          </p>
        </div>
      </div>
      <div className="feishu-bot">
        <span>机器人：</span>
        <BotState s={bot} />
        {bot?.last_event_at && <span className="muted">最近收到消息 {when(bot.last_event_at)}</span>}
        {bot?.enabled && (bot.mode_note || bot.mode === "poll") && (
          <span className="muted">{bot.mode_note || "和七鱼并行：每分钟读一次群消息"}</span>
        )}
        {testOnly && <span className="badge warn">上线测试中：只往 {testOnly.size} 个测试群发</span>}
      </div>
      <div className="table-wrap feishu-chats">
        <table className="t">
          <thead>
            <tr>
              <th>群名</th>
              <th>机器人</th>
              <th>负责人</th>
              <th>消息</th>
              <th>最近消息</th>
              <th />
            </tr>
          </thead>
          <tbody>
            {chats.map((c) => (
              <tr key={c.chat_id} className={c.bot_in ? "" : "muted"}>
                <td className="group-cell">
                  {c.name || <span className="muted">未命名的群</span>}
                  {c.external && <span className="ext">外部</span>}
                  {testOnly?.has(c.chat_id) && <span className="badge send">测试群</span>}
                  {c.last_error && <div className="send-error">{c.last_error}</div>}
                </td>
                <td>
                  {c.bot_in ? (
                    <span className="st"><i className="st-dot online" />{c.bot_name || "在群里"} · {when(c.joined_at)} 进群</span>
                  ) : (
                    <span className="st muted"><i className="st-dot off" />已移出 · {when(c.left_at)}</span>
                  )}
                  {c.bot_in && c.receiving === false && <div className="muted note">测试期暂不收这个群的消息</div>}
                </td>
                <td>{c.owner?.name ?? <span className="muted">没设</span>}</td>
                <td className="muted">{c.message_count}</td>
                <td className="muted">{when(c.last_message_at)}</td>
                <td className="row-actions">
                  {c.bot_in && c.receiving !== false && (
                    <button
                      className="link"
                      disabled={busy === c.chat_id}
                      title="把这个群最近 3 天的消息再拉一遍，补上漏掉的（已经有的不会重复）"
                      onClick={() => sync(c)}
                    >
                      {busy === c.chat_id ? "补拉中…" : "补拉消息"}
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
        {loaded && chats.length === 0 && (
          <p className="empty pad">
            {bot?.enabled ? "机器人还没进任何群。在飞书群设置里点「群机器人 → 添加机器人」，拉进来后这里就会出现" : "飞书还没接上，配好飞书应用后这里会列出机器人进过的群"}
          </p>
        )}
      </div>
      {inGroups.length > 0 && (
        <p className="sub pad">
          机器人在 {inGroups.length} 个群里{chats.length > inGroups.length ? `，另有 ${chats.length - inGroups.length} 个群已移出` : ""}。
        </p>
      )}
    </div>
  );
}
