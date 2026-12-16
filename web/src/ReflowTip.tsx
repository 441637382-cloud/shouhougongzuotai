import { useState } from "react";
import { candidateAction, type InboxItem } from "./api";

interface Props {
  item: InboxItem;
  onDone: () => void;
  onOpenKnowledge: () => void;
  notify: (text: string) => void;
}

/** 回复发出后，AI 觉得是通用问题时在输入框上方提示一次。
 *  检查没问题的（观察中）：告诉回复的人会自动收录，不用确认，不想收可以点不收录；早期版本：加入候选知识，或者不用。 */
export default function ReflowTip({ item, onDone, onOpenKnowledge, notify }: Props) {
  const [busy, setBusy] = useState(false);
  const [hidden, setHidden] = useState(false);
  const cand = item.suggestion?.candidate;
  if (!cand || hidden) return null;
  const auto = cand.auto_state === "observing" || cand.auto_state === "unchecked";

  const act = async (action: "confirm" | "decline") => {
    setBusy(true);
    try {
      await candidateAction(cand.id, action);
      notify(action === "confirm" ? "已加入候选知识，等审核" : "好的，这条不沉淀");
      onDone();
    } catch (e) {
      notify(`操作失败：${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  if (auto)
    return (
      <div className="reflow-tip">
        <span className="reflow-text">
          这次回复会整理成知识，客户没再追问就自动收录，不用你确认：<b>{cand.question}</b>
        </span>
        <span className="reflow-actions">
          <button disabled={busy} onClick={onOpenKnowledge}>先改一改</button>
          <button className="plain" disabled={busy} onClick={() => act("decline")}>不收录</button>
          <button className="plain" disabled={busy} onClick={() => setHidden(true)}>知道了</button>
        </span>
      </div>
    );

  return (
    <div className="reflow-tip">
      <span className="reflow-text">
        刚才回复的问题可以沉淀成知识，下次同类问题 AI 直接答：<b>{cand.question}</b>
      </span>
      <span className="reflow-actions">
        <button className="primary" disabled={busy} onClick={() => act("confirm")}>加入候选知识</button>
        <button disabled={busy} onClick={onOpenKnowledge}>先改一改</button>
        <button className="plain" disabled={busy} onClick={() => act("decline")}>不用</button>
      </span>
    </div>
  );
}
