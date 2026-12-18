// 会话监控的接口（后台 app/api/live.py，口径见 app/metrics/live.py）
import { call, type Channel } from "../api";

export type LiveRange = "today" | "offhours" | "yesterday" | "day";
export type ReplyState = "replied" | "partial" | "waiting" | "missed" | "no_need" | "started";
export type AlertKind = "zero_reply" | "slow" | "long";

export interface LiveHandler {
  id: string;
  name: string;
  team: string | null;
  team_id: string | null;
  assigned_at: string | null;
  /** 怎么到他手上的：「郭文彬 转来」「王博不在线转来」「从某某手上接过来」等；按规则自动分的为空，显示「分到」 */
  how?: string | null;
}

export interface LiveAlert {
  kind: AlertKind;
  label: string;
  detail: string;
  count?: number;
}

export interface LiveRow {
  id: string;
  channel: Channel;
  group_id: string;
  group_name: string;
  single: boolean;
  customer: string | null;
  opened_at: string;
  arrived_at: string;
  continued: boolean;
  off_hours: boolean;
  started_by: string | null;
  handlers: LiveHandler[];
  status: "open" | "unassigned" | "ended";
  ended_at: string | null;
  ended_by: string | null;
  messages: number;
  asked: number;
  waiting: number;
  closed: number;
  reply_state: ReplyState;
  first_reply_at: string | null;
  first_response_seconds: number | null;
  waited_seconds: number | null;
  last_customer_at: string | null;
  last_text: string | null;
  alerts: LiveAlert[];
  mine: boolean;
  can_open: boolean;
}

export interface LiveData {
  range: LiveRange;
  label: string;
  since: string;
  until: string;
  now: string;
  response_minutes: number;
  session_hours: number;
  rows: LiveRow[];
  teams: { id: string; name: string }[];
}

export interface LiveQuery {
  range: LiveRange;
  day?: string;
  response_minutes: number;
  session_hours: number;
}

export function fetchLive(q: LiveQuery): Promise<LiveData> {
  const p = new URLSearchParams({ range: q.range, response_minutes: String(q.response_minutes), session_hours: String(q.session_hours) });
  if (q.range === "day" && q.day) p.set("day", q.day);
  return call<LiveData>(`/api/live/conversations?${p}`);
}
