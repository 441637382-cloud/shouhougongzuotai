import type { ReactNode } from "react";
import type { Message, SenderKind } from "./api";

/** 聊天记录里显示的发送人名字：群里的昵称；拿不到时客户显示 ID 末尾几位，员工显示账号。 */
export function senderName(m: Pick<Message, "sender_name" | "sender_id" | "from_customer">): string {
  if (m.sender_name) return m.sender_name;
  return m.from_customer ? `客户 ·${m.sender_id.slice(-4)}` : m.sender_id;
}

const CJK = /\p{Script=Han}/u;
const WORD = /[\p{L}\p{N}]/u;

/** 头像上的字：和七鱼一样取名字的最后一个字，有汉字时取最后一个汉字。 */
function avatarText(name: string | null, customer: boolean): string {
  if (!name) return customer ? "客" : "员";
  const chars = Array.from(name);
  const pick = (re: RegExp) => [...chars].reverse().find((c) => re.test(c));
  return pick(CJK) ?? pick(WORD) ?? chars[0];
}

const SOURCE: Record<SenderKind, { label: string; title: string }> = {
  internal: { label: "内", title: "本企业员工" },
  wechat: { label: "@微信", title: "微信用户" },
  wecom: { label: "@企业微信", title: "其他企业的企业微信用户" },
  external: { label: "外部", title: "外部人员" },
  corp: { label: "@泡泡", title: "泡泡里的公司同事" },
};

/** 头像。给了 onAt 时可以点：点一下在输入框里 @ 这个人（和企业微信、钉钉里点头像 @ 一样）。 */
export function Avatar({ name, customer, onAt, title }: { name: string | null; customer: boolean; onAt?: () => void; title?: string }) {
  if (onAt) {
    return (
      <button type="button" className="avatar as-btn" title={title} aria-label={title} onClick={onAt}>
        <span className="avatar-txt" aria-hidden>{avatarText(name, customer)}</span>
        <span className="avatar-at" aria-hidden>@</span>
      </button>
    );
  }
  return (
    <span className="avatar" aria-hidden={!title} title={title}>
      {avatarText(name, customer)}
    </span>
  );
}

/** 外部账号但按我方处理：同事用个人微信（或别的企业的号）在群里说话 */
export const isColleague = (m: Pick<Message, "from_customer" | "sender_kind">) => !m.from_customer && m.sender_kind !== "internal";

const COLLEAGUE = { label: "同事", title: "同事的个人微信等外部账号，按我方处理：不生成 AI 建议，说的话算作回复" };

/** 别的组用来回客户的号（中台技术支持看小易、小数这类）：放左边，标是哪个组的号，和客户、同事自己的号分开 */
export const otherAccount = (team?: string | null) => ({
  label: team ? `我方·${team}` : "我方号",
  title: `${team ? `${team}` : "别的组"}回客户用的号，不是你们组的号（你们组的号发的放在右边）`,
});

const pad = (n: number) => String(n).padStart(2, "0");

/** 消息旁的时间，精确到秒：今天的只写「14:46:02」，昨天的写「昨天 14:46:02」，更早的带日期「12/4 14:46:02」，不是今年的再带上年份 */
function msgTime(iso: string, now = new Date()): string {
  const d = new Date(iso);
  const hms = `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
  if (d.toDateString() === now.toDateString()) return hms;
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  if (d.toDateString() === yesterday.toDateString()) return `昨天 ${hms}`;
  const year = d.getFullYear() === now.getFullYear() ? "" : `${d.getFullYear()}/`;
  return `${year}${d.getMonth() + 1}/${d.getDate()} ${hms}`;
}

/** 鼠标停在时间上时的完整说法：「2026年12月4日周四 14:46:02」 */
const fullTime = (iso: string) => {
  const d = new Date(iso);
  const date = d.toLocaleDateString("zh-CN", { year: "numeric", month: "long", day: "numeric", weekday: "short" });
  return `${date} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
};

/** 气泡上方一行：昵称、来源（内部 / 微信 / 企业微信 / 泡泡 / 同事）、时间（at 是 ISO 时间）。给了 onTag 时来源标签可以点（管理员标同事用）。 */
export function SenderLine({
  name, kind, at, colleague, account, onTag, tagHint, children,
}: {
  name: string;
  kind: SenderKind;
  at: string;
  colleague?: boolean;
  /** 别的组回客户用的号：标签换成「我方·组名」 */
  account?: { label: string; title: string };
  onTag?: () => void;
  tagHint?: string;
  children?: ReactNode;
}) {
  const src = account ?? (colleague ? COLLEAGUE : SOURCE[kind]);
  const cls = `src-tag ${account ? "account" : colleague ? "colleague" : kind}`;
  return (
    <div className="who">
      <span className="who-name">
        <span className="nm">{name}</span>
        {onTag ? (
          <button type="button" className={`${cls} as-btn`} title={tagHint ? `${src.title}。${tagHint}` : src.title} onClick={onTag}>
            {src.label}
          </button>
        ) : (
          <span className={cls} title={src.title}>
            {src.label}
          </span>
        )}
      </span>
      <time dateTime={at} title={fullTime(at)}>{msgTime(at)}</time>
      {children}
    </div>
  );
}
