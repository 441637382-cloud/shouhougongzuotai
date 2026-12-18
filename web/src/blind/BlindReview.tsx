import { useCallback, useEffect, useState } from "react";
import { fetchMyBlind, judgeBlind, VERDICTS, type BlindItem, type BlindVerdict } from "./api";

/** 一条：客户问了什么、AI 怎么写的，点一个判断就存；存完卡片还开着，可以补一句备注或改判断 */
function BlindCard({ item, onJudged }: { item: BlindItem; onJudged: (next: BlindItem) => void }) {
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState(item.note ?? "");
  const [error, setError] = useState<string | null>(null);
  const save = (verdict: BlindVerdict, nextNote = note) => {
    setBusy(true);
    setError(null);
    const clean = nextNote.trim() || null;
    judgeBlind(item.id, verdict, clean)
      .then(() => onJudged({ ...item, verdict, note: clean }))
      .catch((e: Error) => setError(e.message))
      .finally(() => setBusy(false));
  };
  // 已经评过、又补了备注：离开输入框时连判断一起再存一次
  const saveNote = () => {
    if (item.verdict && (note.trim() || null) !== item.note) save(item.verdict);
  };

  return (
    <article className={`cand blind ${item.verdict ? "judged" : ""}`}>
      <header className="cand-head">
        {item.product && <span className="gap-why reason">{item.product}</span>}
        {item.verdict && (
          <span className="blind-done">
            已保存：<b>{VERDICTS.find((v) => v.key === item.verdict)?.label}</b>
          </span>
        )}
      </header>
      <div className="cand-body blind-body">
        {item.history.length > 0 && (
          <div className="blind-history" aria-label="前面的聊天">
            {item.history.map((h, i) => (
              <p key={i}>
                <span>{h.who}</span>
                {h.text}
              </p>
            ))}
          </div>
        )}
        <label>
          <span>客户这次问的</span>
          <p className="cand-q">{item.question}</p>
        </label>
        <label>
          <span>AI 写的回复（评这一条）</span>
          <p className="cand-a">{item.ai_reply || "AI 没写出回复"}</p>
        </label>
        {item.short_reply && item.short_reply !== item.ai_reply && (
          <p className="blind-refs">AI 另给的一句话版本，只作参考：{item.short_reply}</p>
        )}
        {item.references.length > 0 && <p className="blind-refs">AI 依据的资料：{item.references.join("；")}</p>}
        <div className="blind-verdicts" role="group" aria-label="换我来回，这条能不能发">
          {VERDICTS.map((v) => (
            <button
              key={v.key}
              className={`why-chip ${item.verdict === v.key ? "on" : ""}`}
              aria-pressed={item.verdict === v.key}
              disabled={busy}
              title={v.hint}
              onClick={() => save(v.key)}
            >
              {v.label}
            </button>
          ))}
        </div>
        <input
          className="blind-note"
          placeholder="补充原因（选填），如：V9 菜单名已改"
          value={note}
          maxLength={200}
          onChange={(e) => setNote(e.target.value)}
          onBlur={saveNote}
          onKeyDown={(e) => e.key === "Enter" && saveNote()}
        />
        {error && <p className="error">{error}</p>}
      </div>
    </article>
  );
}

/**
 * 每周盲评：每周一从上一周抽 50 条，分给别组的同事，每人十条左右，判断 AI 写的对不对。
 * 用来知道「AI 真不会」到底占多少，和采纳率分开看（采纳率低也可能只是大家没用）。
 */
export default function BlindReview() {
  const [items, setItems] = useState<BlindItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    setLoading(true);
    fetchMyBlind()
      .then((r) => {
        setItems(r);
        setError(null);
      })
      .catch((e: Error) => setError(e.message))
      .finally(() => setLoading(false));
  }, []);
  useEffect(load, [load]);

  const left = items.filter((i) => !i.verdict).length;
  return (
    <div className="cand-list blind-list">
      <p className="kn-banner">
        {items.length > 0 && <b>这周给你 {items.length} 条，还剩 {left} 条。</b>}
        看客户问的和 AI 写的（看不到同事怎么回的），按「换我来回，这条能不能发」点一个。只看 AI 的水平，不考核谁。
      </p>
      {error && <p className="error pad">加载失败：{error}</p>}
      {loading && <p className="empty pad">加载中…</p>}
      {!loading && !error && items.length === 0 && <p className="empty pad">这周分给你的都评完了，下周一会再抽。</p>}
      {items.map((item) => (
        <BlindCard key={item.id} item={item} onJudged={(next) => setItems((list) => list.map((i) => (i.id === next.id ? next : i)))} />
      ))}
    </div>
  );
}
