import { useEffect, useRef, useState, type ReactNode } from "react";
import { Search } from "lucide-react";
import { searchConversation, type Channel, type Message, type SenderOption } from "./api";
import { senderName } from "./Sender";
import { ownText, parseQuote } from "./quoteText";

/** 北京时间的日期 YYYY-MM-DD（日期框的上限用） */
const today = () => new Date(Date.now() + 8 * 3600_000).toISOString().slice(0, 10);

function when(iso: string): string {
  const d = new Date(iso);
  const pad = (n: number) => String(n).padStart(2, "0");
  const sameYear = d.getFullYear() === new Date().getFullYear();
  return `${sameYear ? "" : `${d.getFullYear()}-`}${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** 长文字从关键字前面一点开始截 */
function cut(text: string, q: string, len = 140): string {
  const flat = text.replace(/\s+/g, " ").trim();
  const at = q ? flat.toLowerCase().indexOf(q.toLowerCase()) : -1;
  const from = at > 24 ? at - 16 : 0;
  return `${from > 0 ? "…" : ""}${flat.slice(from, from + len)}${from + len < flat.length ? "…" : ""}`;
}

/** 列表里显示的一段：引用回复先放回复，引用的话放后面括号里（关键字可能在引用里）；文件、图片没文字时显示文件名 */
function snippet(m: Message, q: string): string {
  const quote = m.msg_type === "text" ? parseQuote(m.content) : null;
  if (quote) return `${cut(quote.reply, q, 60)}（引用${quote.who ? ` ${quote.who}` : ""}：${cut(quote.quoted, q, 80)}）`;
  if (!m.content.trim() || (m.attachment && !m.content.toLowerCase().includes(q.toLowerCase()))) {
    return m.attachment?.filename ? `${m.content.trim() ? `${m.content.trim()} ` : ""}${m.attachment.filename}` : cut(m.content, q);
  }
  return cut(m.msg_type === "text" ? ownText(m.content) : m.content, q);
}

function highlight(text: string, q: string): ReactNode {
  if (!q) return text;
  const out: ReactNode[] = [];
  const lower = text.toLowerCase();
  const key = q.toLowerCase();
  let i = 0;
  for (let at = lower.indexOf(key); at >= 0; at = lower.indexOf(key, i)) {
    if (at > i) out.push(text.slice(i, at));
    out.push(<mark key={at}>{text.slice(at, at + q.length)}</mark>);
    i = at + q.length;
  }
  out.push(text.slice(i));
  return out;
}

/**
 * 会话页「查找」：在这个群的聊天记录里按关键字、谁说的、哪天查（12-09 胡耀民提），点一条跳到那条消息。
 * 换群时父组件按群重建，条件跟着清空；同一个群里关掉再打开，条件和结果还在。
 */
export default function ChatSearch(props: {
  channel: Channel;
  groupId: string;
  /** 跳到这条消息（聊天记录里没加载到的，父组件按它前后重新加载） */
  onJump: (messageId: string) => void;
  onOpen?: () => void;
}) {
  const { channel, groupId, onJump } = props;
  const [open, setOpen] = useState(false);
  const [q, setQ] = useState("");
  const [who, setWho] = useState("");
  const [day, setDay] = useState("");
  const [senders, setSenders] = useState<SenderOption[]>([]);
  const [hits, setHits] = useState<Message[] | null>(null);
  const [more, setMore] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const box = useRef<HTMLDivElement>(null);
  const words = q.trim();
  const asked = !!(words || who || day);

  useEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => !box.current?.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", away);
    document.addEventListener("keydown", esc);
    return () => {
      document.removeEventListener("mousedown", away);
      document.removeEventListener("keydown", esc);
    };
  }, [open]);

  // 条件变了就查（打字时停一下再查）；没给条件时只取说过话的人
  useEffect(() => {
    if (!open) return;
    let alive = true;
    const t = window.setTimeout(
      () => {
        setLoading(true);
        searchConversation(channel, groupId, { q: words, sender_id: who, start: day, end: day })
          .then((r) => {
            if (!alive) return;
            setSenders(r.senders);
            setHits(asked ? r.hits : null);
            setMore(r.has_more);
            setError(null);
          })
          .catch((e: Error) => alive && setError(e.message))
          .finally(() => alive && setLoading(false));
      },
      words ? 300 : 0,
    );
    return () => {
      alive = false;
      window.clearTimeout(t);
    };
  }, [open, words, who, day, asked, channel, groupId]);

  return (
    <div className="chat-search" ref={box}>
      <button
        className="chat-search-btn"
        aria-expanded={open}
        title="查找聊天记录：按关键字、谁说的、哪天"
        aria-label="查找聊天记录"
        onClick={() => {
          if (!open) props.onOpen?.();
          setOpen(!open);
        }}
      >
        <Search size={15} aria-hidden />
      </button>
      {open && (
        <div className="search-pop" role="dialog" aria-label="查找聊天记录">
          <input
            className="search-q"
            autoFocus
            value={q}
            onChange={(e) => setQ(e.target.value)}
            placeholder="输关键字，如报错的几个字、文件名"
          />
          <div className="search-filters">
            <select value={who} onChange={(e) => setWho(e.target.value)} aria-label="谁说的">
              <option value="">所有人</option>
              {senders.map((s) => (
                <option key={s.sender_id} value={s.sender_id}>
                  {s.name}（{s.count} 条）
                </option>
              ))}
            </select>
            <input type="date" value={day} max={today()} onChange={(e) => setDay(e.target.value)} aria-label="哪天" />
            {asked && (
              <button
                className="link"
                onClick={() => {
                  setQ("");
                  setWho("");
                  setDay("");
                }}
              >
                清空
              </button>
            )}
          </div>
          {error && <p className="error">查找失败：{error}</p>}
          {!error && hits === null && <p className="hint">输关键字，或选是谁说的、哪天说的，查到后点一条跳过去</p>}
          {!error && hits !== null && hits.length === 0 && !loading && <p className="hint">没找到，换个说法或放宽条件试试</p>}
          {hits && hits.length > 0 && (
            <ul className="search-hits">
              {hits.map((m) => (
                <li key={m.id}>
                  <button
                    onClick={() => {
                      setOpen(false);
                      onJump(m.id);
                    }}
                  >
                    <span className="hit-top">
                      <b className={m.from_customer ? "cust" : ""}>{senderName(m)}</b>
                      <time>{when(m.sent_at)}</time>
                    </span>
                    <span className="hit-text">{highlight(snippet(m, words), words)}</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
          {hits && more && <p className="hint">只列出最近 {hits.length} 条，缩小范围（选人或日期）再查</p>}
        </div>
      )}
    </div>
  );
}
