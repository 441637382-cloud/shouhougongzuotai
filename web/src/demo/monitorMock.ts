import type { MonitorEvent, MonitorItem, MonitorOverview } from "../api";
import { MockHttpError } from "./httpError";

/** 演示：团队设置 · 告警。客服电脑2 企业微信没登录、知识同步没在跑，其余正常。 */
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString();

function item(key: string, group: string, name: string, status: MonitorItem["status"], extra: Partial<MonitorItem> = {}): MonitorItem {
  return { key, group, name, status, detail: null, since: ago(300), checked_at: ago(0), notified_at: null, notify_count: 0, muted: false, ...extra };
}

const ITEMS: MonitorItem[] = [
  item("wecom_archive", "企业微信", "会话存档收消息", "ok"),
  item("wecom_quiet", "企业微信", "工作时间 45 分钟没进新消息", "ok"),
  item("send_agent:客服电脑1", "企业微信", "发送电脑 客服电脑1（数帆小易）", "ok"),
  item("send_agent:客服电脑2", "企业微信", "发送电脑 客服电脑2（平台-小数）", "bad", {
    detail: "在线但企业微信没就绪：企业微信未登录（只看到了登录窗口），请在这台电脑上登录客服账号",
    since: ago(34), notified_at: ago(28), notify_count: 1,
  }),
  item("send_fail:wecom:客服电脑1", "企业微信", "发送结果 客服电脑1（数帆小易）", "ok"),
  item("send_fail:wecom:客服电脑2", "企业微信", "发送结果 客服电脑2（平台-小数）", "idle", { detail: "最近 6 小时没有发送" }),
  item("send_backlog:wecom", "企业微信", "企业微信发送排队", "ok"),
  item("dingtalk", "钉钉", "钉钉 小易", "ok"),
  item("send_fail:dingtalk", "钉钉", "钉钉发送结果", "ok"),
  item("send_backlog:dingtalk", "钉钉", "钉钉发送排队", "ok"),
  item("feishu_listen:cli_a", "飞书", "BI-小易（实时收消息）", "ok"),
  item("feishu_poll:cli_b", "飞书", "平台-小帆（轮询收消息）", "ok"),
  item("send_fail:feishu", "飞书", "飞书发送结果", "ok"),
  item("send_backlog:feishu", "飞书", "飞书发送排队", "ok"),
  item("ep_relay", "EP", "EP 转发（经发送电脑）", "ok"),
  item("ep_calls", "EP", "EP 接口", "ok"),
  item("llm", "AI", "AI 回复建议（模型网关）", "ok"),
  item("vision", "AI", "识图", "ok"),
  item("embedding", "AI", "向量模型", "ok"),
  item("knowledge", "AI", "售后数字人知识检索", "ok"),
  item("customers_sync", "定时任务", "客户档案同步（每小时）", "ok"),
  item("owners_fill", "定时任务", "按任务表补群负责人", "ok"),
  item("route_waiting", "定时任务", "没人接的会话自动分配", "ok"),
  item("auto_review", "定时任务", "知识自动审核", "ok"),
  item("ticket_sweep", "定时任务", "工单巡检（时限提醒、EP 状态同步）", "ok"),
  item("eval_refresh", "定时任务", "滚动题库每天补题（2 点）", "ok"),
  item("eval_weekly", "定时任务", "每周评测（周一 3 点）", "ok"),
  item("eval_schedule", "定时任务", "评测定时任务", "ok"),
  item("popo_channel", "泡泡", "泡泡机器人（技术支持小易）", "ok"),
  item("popo_receive", "泡泡", "泡泡收消息", "ok"),
  item("send_fail:popo", "泡泡", "泡泡发送结果", "ok"),
  item("send_backlog:popo", "泡泡", "泡泡发送排队", "ok"),
  item("popo_feedback", "泡泡", "泡泡群反馈回「收到」", "ok"),
  item("cards_sync", "定时任务", "知识同步到数字人（每天 18:30）", "bad", {
    detail: "5 条审核通过的知识超过 30 小时还没同步到数字人（最早 12-2 15:10 通过；上次同步 11-30 18:30），每天的同步可能没在跑",
    since: ago(120), notified_at: ago(118), notify_count: 1,
  }),
  item("ops_support", "定时任务", "运营看板数据刷新", "ok"),
];

const EVENTS: MonitorEvent[] = [
  {
    id: 3, created_at: ago(28), kind: "problem", title: "【工作台告警】企业微信·发送电脑 客服电脑2（平台-小数） 出问题",
    body: "**出问题**\n- **企业微信·发送电脑 客服电脑2（平台-小数）**：在线但企业微信没就绪：企业微信未登录（只看到了登录窗口），请在这台电脑上登录客服账号（17:09 起，已 6 分钟）",
    receivers: ["yiyongjie@corp.netease.com"], ok: true, error: null,
  },
  {
    id: 2, created_at: ago(118), kind: "problem", title: "【工作台告警】定时任务·知识同步到数字人（每天 18:30） 出问题",
    body: "**出问题**\n- **定时任务·知识同步到数字人（每天 18:30）**：5 条审核通过的知识超过 30 小时还没同步到数字人（最早 12-2 15:10 通过；上次同步 11-30 18:30），每天的同步可能没在跑（15:40 起，已 2 分钟）",
    receivers: ["yiyongjie@corp.netease.com"], ok: true, error: null,
  },
  {
    id: 1, created_at: ago(125), kind: "test", title: "【工作台告警·测试】泡泡告警能收到",
    body: "这是 易永洁 在工作台「团队设置 · 告警」里点的测试，不是真的出问题。",
    receivers: ["yiyongjie@corp.netease.com"], ok: true, error: null,
  },
];

const state = {
  receivers: ["yiyongjie@corp.netease.com"],
  after: 5,
  repeat: 30,
  drill: null as MonitorOverview["drill"],
};

function overview(): MonitorOverview {
  const drill = state.drill && Date.parse(state.drill.until) > Date.now() ? state.drill : null;
  const items = drill
    ? [...ITEMS, item("drill", "演练", "演练（模拟故障）", "bad", { detail: `这是演练，不是真的出问题：${drill.by}点了「演练」`, since: drill.started })]
    : ITEMS;
  return {
    items, checked_at: ago(0), check_error: null, interval_seconds: 60, enabled: true,
    receivers: state.receivers,
    people: [
      { name: "易永洁", email: "yiyongjie@corp.netease.com" },
      { name: "王松", email: "wangsong03@corp.netease.com" },
      { name: "余聪勇", email: "yucongyong@corp.netease.com" },
    ],
    after_minutes: state.after, repeat_minutes: state.repeat, repeat_max_minutes: 240, popo_ready: true,
    link: "https://help-analysis.163yun.com/#team/alerts", drill, events: EVENTS,
  };
}

export function handleMonitor(path: string, method: string, data: Record<string, unknown>): unknown {
  if (path === "monitor" && method === "GET") return overview();
  if (path === "monitor/check") return overview();
  if (path === "monitor/settings" && method === "PUT") {
    if (Array.isArray(data.receivers)) state.receivers = (data.receivers as string[]).map((r) => (r.includes("@") ? r : `${r}@corp.netease.com`));
    if (typeof data.after_minutes === "number") state.after = data.after_minutes;
    if (typeof data.repeat_minutes === "number") state.repeat = data.repeat_minutes;
    return overview();
  }
  const mute = path.match(/^monitor\/items\/(.+)\/mute$/);
  if (mute) {
    const hit = ITEMS.find((i) => i.key === decodeURIComponent(mute[1]));
    if (hit) hit.muted = Boolean(data.muted);
    return overview();
  }
  if (path === "monitor/test") {
    if (!state.receivers.length) throw new MockHttpError(502, "测试告警没发出去：还没设接收人");
    EVENTS.unshift({ id: EVENTS.length + 1, created_at: ago(0), kind: "test", title: "【工作台告警·测试】泡泡告警能收到",
      body: "这是 易永洁 在工作台「团队设置 · 告警」里点的测试，不是真的出问题。", receivers: state.receivers, ok: true, error: null });
    return overview();
  }
  if (path === "monitor/drill" && method === "POST") {
    state.drill = { started: ago(0), until: new Date(Date.now() + Number(data.minutes ?? 3) * 60_000).toISOString(), by: "易永洁" };
    return overview();
  }
  if (path === "monitor/drill" && method === "DELETE") {
    state.drill = null;
    return overview();
  }
  return undefined;
}
