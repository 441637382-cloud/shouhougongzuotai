// 会话监控的演示数据：「现在」固定为今天北京时间 11:02，早上一批会话，有的回了、有的超时、有的昨晚下班后进来
import type { LiveAlert, LiveData, LiveHandler, LiveRange, LiveRow } from "../live/api";

const DAY = 86_400_000;

function beijingToday(offsetDays = 0) {
  const d = new Date(Date.now() + 8 * 3600_000 - offsetDays * DAY);
  return d.toISOString().slice(0, 10);
}

/** 北京时间某天 时:分 → ISO；day 是相对今天往前几天 */
function bj(day: number, h: number, m: number) {
  return new Date(`${beijingToday(day)}T${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:00+08:00`).toISOString();
}

const NOW = bj(0, 11, 2);

const TEAMS = [
  { id: "team-bi", name: "BI 组" },
  { id: "team-zt", name: "中台组" },
  { id: "team-ops", name: "中台运维" },
  { id: "team-bi-ops", name: "BI 运维" },
];
const PEOPLE: Record<string, [string, string]> = {
  李四: ["u-lisi", ""],
  姜瑜: ["u-jiangyu", "team-bi"],
  宋奔: ["u-songben", "team-bi"],
  唐已杰: ["u-tangyijie", "team-zt"],
  陆宣任: ["u-luxuanren", "team-zt"],
  胡耀民: ["u-huyaomin", "team-bi-ops"],
};

function h(name: string, at: string | null): LiveHandler {
  const [id, team] = PEOPLE[name];
  return { id, name, team: TEAMS.find((t) => t.id === team)?.name ?? null, team_id: team || null, assigned_at: at };
}

const ZERO = (ended: boolean, minutes = 30): LiveAlert => ({
  kind: "zero_reply", label: "坐席零回复",
  detail: ended ? "会话结束了，客户的消息我方一句没回" : `客户第一条消息等了超过 ${minutes} 分钟，我方还一句没回`,
});
const SLOW = (detail: string, count = 1): LiveAlert => ({ kind: "slow", label: "响应超时", count, detail });
const LONG = (hours: number, open = true): LiveAlert => ({
  kind: "long", label: "会话超时", detail: `${open ? "开了" : "从开始到结束"} ${hours.toFixed(1)} 个工作小时，超过 4 小时${open ? "还没结束" : ""}`,
});

let seq = 0;
function row(p: Partial<LiveRow> & Pick<LiveRow, "group_name" | "arrived_at">): LiveRow {
  seq += 1;
  return {
    id: `live-${seq}`, channel: "wecom", group_id: `lg-${seq}`, single: false, customer: null,
    opened_at: p.arrived_at, continued: false, off_hours: false, started_by: null, handlers: [], status: "open",
    ended_at: null, ended_by: null, messages: 1, asked: 1, waiting: 0, closed: 0, reply_state: "replied",
    first_reply_at: null, first_response_seconds: null, waited_seconds: null, last_customer_at: p.arrived_at,
    last_text: null, alerts: [], mine: false, can_open: true, ...p,
  };
}

function rows(me: string): LiveRow[] {
  seq = 0;
  const all: LiveRow[] = [
    row({ group_name: "BD-证券客户-支持群", customer: "示例证券", arrived_at: bj(0, 10, 56), handlers: [h("唐已杰", bj(0, 10, 56))],
      reply_state: "waiting", waiting: 1, waited_seconds: 360, last_text: "离线同步任务一直卡在 99%，能帮忙看下吗" }),
    row({ group_id: "g1", group_name: "银行客户-有数项目群", customer: "示例银行", arrived_at: bj(0, 10, 41), handlers: [h("姜瑜", bj(0, 10, 41))],
      reply_state: "replied", first_response_seconds: 180, first_reply_at: bj(0, 10, 44), messages: 3, asked: 2,
      last_text: "好的，我们下午按这个步骤再导一次" }),
    row({ channel: "feishu", group_id: "g3", group_name: "零售客户-有数运维群", customer: "示例山川零售", arrived_at: bj(0, 10, 12), handlers: [h("宋奔", bj(0, 10, 12)), h("胡耀民", bj(0, 10, 20))],
      reply_state: "partial", waiting: 1, waited_seconds: 2460, first_response_seconds: 300, messages: 4, asked: 3,
      alerts: [SLOW("1 条还在等，最久等了 41 分钟")], last_text: "数据集同步失败了，日志里报超时" }),
    row({ group_name: "制造客户-有数项目群", customer: "示例制造", arrived_at: bj(0, 9, 47), status: "unassigned",
      reply_state: "waiting", waiting: 2, waited_seconds: 4500, messages: 2, asked: 2,
      alerts: [ZERO(false), SLOW("2 条还在等，最久等了 75 分钟", 2)], last_text: "仪表板打开很慢，领导在催" }),
    row({ channel: "dingtalk", group_id: "g7", group_name: "保险客户-知数交付群", customer: "保险客户", arrived_at: bj(0, 9, 32), handlers: [h("陆宣任", bj(0, 9, 32))],
      reply_state: "replied", first_response_seconds: 2280, status: "ended", ended_at: bj(0, 10, 30), ended_by: "陆宣任",
      alerts: [SLOW("1 条超过 30 分钟才回")], last_text: "收到，谢谢" }),
    row({ group_id: "g8", group_name: "能源客户-BD 数据中台群", customer: "示例能源", arrived_at: bj(0, 9, 15), handlers: [h("姜瑜", bj(0, 9, 15))],
      reply_state: "replied", first_response_seconds: 120, messages: 2, asked: 1, last_text: "权限配置好了吗" }),
    row({ group_id: "g4", group_name: "券商客户-BI+BD 支持群", customer: "示例证券", arrived_at: bj(0, 9, 5), opened_at: bj(1, 14, 20), continued: true,
      handlers: [h("宋奔", bj(1, 14, 20)), h("唐已杰", bj(1, 14, 22))], reply_state: "replied", first_response_seconds: 600,
      alerts: [LONG(5.2)], last_text: "今天上午能给个结论吗" }),
    row({ group_id: "g6", group_name: "物流客户-有数项目群", customer: "示例物流", arrived_at: bj(0, 8, 37), off_hours: true, handlers: [h("李四", bj(0, 8, 37))],
      reply_state: "replied", first_response_seconds: 240, first_reply_at: bj(0, 9, 4), last_text: "早上好，昨天那个报错又出现了" }),
    row({ channel: "dingtalk", group_id: "g2", group_name: "制造客户-知数交付群", customer: "制造客户", arrived_at: bj(0, 7, 52), off_hours: true, status: "ended", ended_at: bj(0, 9, 12), ended_by: "唐已杰",
      handlers: [h("唐已杰", bj(0, 7, 52))], reply_state: "missed", closed: 1, alerts: [ZERO(true), SLOW("1 条结束时都没回")], last_text: "麻烦明天帮忙确认下版本号" }),
    row({ group_name: "银行客户-知数运维群", customer: "示例银行", arrived_at: bj(1, 21, 18), off_hours: true, handlers: [h("姜瑜", bj(1, 21, 18))],
      reply_state: "replied", first_response_seconds: 360, first_reply_at: bj(0, 9, 6), messages: 3, asked: 2, last_text: "明早上班后帮忙看下这个告警" }),
    row({ group_name: "BD-能源客户-支持群", customer: "示例能源", arrived_at: bj(1, 19, 3), off_hours: true, handlers: [h("陆宣任", bj(1, 19, 3))],
      reply_state: "no_need", asked: 0, last_text: "好的，辛苦了" }),
    row({ group_id: "g10", group_name: "百货客户-有数项目群", customer: "示例百货", arrived_at: bj(0, 10, 2), started_by: "姜瑜", handlers: [h("姜瑜", bj(0, 10, 2))],
      reply_state: "started", asked: 0, messages: 0, last_text: null }),
  ];
  // 演示里非管理员只能打开自己接的群；「下班留言」只要昨晚 18:30 后到今天 9:00 前进来的
  return all.map((r) => {
    const mine = r.handlers.some((x) => x.name === me);
    return { ...r, mine, can_open: me === "李四" || mine, last_text: me === "李四" || mine ? r.last_text : null };
  }).sort((a, b) => b.arrived_at.localeCompare(a.arrived_at));
}

export function handleLive(path: string, query: URLSearchParams, me: string): unknown {
  if (path !== "live/conversations") return undefined;
  const range = (query.get("range") ?? "today") as LiveRange;
  const all = rows(me);
  const since = range === "offhours" ? bj(1, 18, 30) : range === "today" ? bj(0, 0, 0) : bj(1, 0, 0);
  const until = range === "offhours" ? bj(0, 9, 0) : range === "today" ? NOW : bj(0, 0, 0);
  const picked = range === "yesterday" || range === "day"
    ? all.filter((r) => r.opened_at >= since && r.opened_at < until)
    : all.filter((r) => r.arrived_at >= since && r.arrived_at < until);
  const y = beijingToday(1);
  const t = beijingToday(0);
  const label = range === "offhours"
    ? `${Number(y.slice(5, 7))}月${Number(y.slice(8))}日 18:30 下班后到${Number(t.slice(5, 7))}月${Number(t.slice(8))}日 9:00 上班`
    : range === "today" ? "今天" : `${Number(y.slice(5, 7))}月${Number(y.slice(8))}日`;
  const data: LiveData = {
    range, label, since, until, now: NOW, response_minutes: Number(query.get("response_minutes") ?? 30),
    session_hours: Number(query.get("session_hours") ?? 4), rows: picked, teams: TEAMS,
  };
  return data;
}
