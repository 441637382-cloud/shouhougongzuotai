/**
 * 技术支持和运维分工（如 BI 组和 BI 运维组共用数帆小易一个号）：
 * AI 判断每一轮客户问题归谁，两边都要的一轮两人各回各的部分。
 */
import { SIDE_LABEL, type Handler, type Side, type SideDone, type StaffBrief, type Suggestion, type TeamBrief } from "./api";

/** 被对方处理掉的状态（采纳、改了发、后面一并回复、标了无需回复） */
const RESOLVED: Suggestion["status"][] = ["adopted", "edited", "answered", "dismissed"];

export const otherSide = (side: Side): Side => (side === "ops" ? "support" : "ops");

/** 名字后面标一下是运维（技术支持是默认，不标，免得太长） */
export const withSide = (who: StaffBrief | null | undefined, side?: Side | null) =>
  who ? (side === "ops" ? `${who.name}（运维）` : who.name) : "";

/** 这一轮归谁：只标运维、两边都要的（归技术支持的是默认，不标） */
export function DutyTag({ s, compact }: { s: Suggestion; compact?: boolean }) {
  if (s.duty !== "ops" && s.duty !== "both") return null;
  const text = s.duty === "ops" ? (compact ? "运维" : "运维的问题") : compact ? "技术支持+运维" : "技术支持和运维都要";
  const tip =
    s.duty === "ops"
      ? "AI 判断这一轮是运维的事（部署、升级、服务器、宕机这类），分给运维处理"
      : "AI 判断这一轮技术支持和运维都要参与，两人各回各的部分，技术支持负责对客户收口";
  return (
    <span className={`duty-tag ${s.duty}`} title={`${tip}${s.duty_reason ? `。AI 的理由：${s.duty_reason}` : ""}`}>
      {text}
    </span>
  );
}

/**
 * 两边都要的一轮，对方已经处理了、我这边还没回：返回对方处理的那条记录（没有记录时用处理人凑一条）。
 * 不是这种情况返回 null。
 */
export function waitingOnMe(s: Suggestion, mySide: Side | null): SideDone | null {
  if (!mySide || s.duty !== "both" || !RESOLVED.includes(s.status)) return null;
  const done = s.sides_done ?? [];
  if (done.some((d) => d.side === mySide)) return null;
  return (
    done.find((d) => d.side !== mySide) ?? {
      side: otherSide(mySide),
      by: s.handled_by ?? "我方",
      at: s.handled_at ?? "",
      how: s.status === "dismissed" ? "skip" : "reply",
    }
  );
}

/** 对方怎么处理的，一句话：「张三 已回复（技术支持）」 */
export function doneText(d: SideDone): string {
  const side = SIDE_LABEL[d.side];
  if (d.how === "skip") return `${d.by} 看过了，${side}这边不用回`;
  if (d.how === "end") return `${d.by} 结束了${side}这边`;
  if (d.how === "group") return `${d.by} 在群里回了`;
  return `${d.by} 已回复（${side}）`;
}

/** 聊天记录里那一轮下面：对方回过了，我这边还没回 */
export function SideChip({ done, mySide, busy, onSkip }: { done: SideDone; mySide: Side; busy: boolean; onSkip: () => void }) {
  return (
    <span
      className="chip-status side-wait"
      title={`这一轮技术支持和运维都要处理。${doneText(done)}，${SIDE_LABEL[mySide]}这边还算你的待处理；要补充就直接在下面回，不用补充点「这边不用回」`}
    >
      {doneText(done)} · {SIDE_LABEL[mySide]}这边还没回
      <button className="link" disabled={busy} onClick={onSkip}>
        这边不用回
      </button>
    </span>
  );
}

/** 我在这个会话里是哪一边：处理人里是我的那一位的 side */
export function mySideOf(me: { id: string }, handlers: Handler[]): Side | null {
  return handlers.find((h) => h.id === me.id)?.side ?? null;
}

/** 还没人处理的组（可以「拉 X 一起处理」）：这个群该各有一人的组里，没有处理人负责的 */
export function missingTeams(teams: TeamBrief[], handlers: Handler[], open: boolean): TeamBrief[] {
  if (!open) return [];
  const covered = new Set(handlers.map((h) => h.team_id).filter(Boolean));
  return teams.filter((t) => !covered.has(t.id));
}

/** 处理人的名字，运维那边的、请来协助的后面标一下 */
export const handlerName = (h: Handler) => (h.assist ? `${h.name}（协助）` : withSide(h, h.side));

/** 几个人一起处理时，悬停看各是哪个组：「唐已杰 · BI 组」 */
export const handlersTip = (handlers: Handler[], meId?: string) =>
  handlers
    .map((h) => `${h.name}${h.id === meId ? "（我）" : ""}${h.assist ? " · 协助" : h.team_name ? ` · ${h.team_name}` : ""}`)
    .join("\n");
