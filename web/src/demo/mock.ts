// 演示模式：不连后台，接口全部用内置的假数据应答，只用来看界面效果。
import type {
  DingTalkChat,
  DingTalkLogin,
  FeishuChat,
  PopoChats,
  AdoptionRow,
  Attachment,
  Candidate,
  Channel,
  ChatTurn,
  ConversationEnd,
  ConversationStart,
  ConversationTakeover,
  ConversationJoin,
  DirectoryGroup,
  Gap,
  GapState,
  Group,
  Handler,
  InboxItem,
  KnowledgeRef,
  Member,
  Message,
  SenderKind,
  SendAgent,
  SendRoute,
  SendTask,
  SsoAccount,
  Staff,
  StaffBrief,
  Suggestion,
  Team,
  TeamBrief,
} from "../api";
import { SEND_HELP } from "../api";
import { handleCustomers, linkedCustomer } from "./customerMock";
import { handleUpgrades } from "./upgradeMock";
import { handlePortal } from "./portalMock";
import { handleEval } from "./evalMock";
import { handleOps } from "./opsMock";
import { handleMetrics } from "./metricsMock";
import { handleReports } from "./reportMock";
import { handleLive } from "./liveMock";
import { handleRepurchase } from "./repurchaseMock";
import { MockHttpError } from "./httpError";
import { handleTickets } from "./ticketMock";
import { handleHelpVideos } from "./helpMock";
import { handleMonitor } from "./monitorMock";
import { briefOf } from "../quoteText";

/** 演示里的秒数按时分算出来，固定又不全是 :00（消息旁的时间精确到秒） */
const sec = (h: number, m: number) => (h * 7 + m * 13) % 60;

const at = (h: number, m: number) => {
  const d = new Date();
  d.setHours(h, m, sec(h, m), 0);
  return d.toISOString();
};

let seq = 0;
/** 企业微信只能撤回 24 小时内的消息，按钮比时限早一点关 */
const RECALL_MS = 24 * 3600_000 - 30_000;

// 演示里登录的是管理员李四
const TEAMS: Team[] = [
  { id: "team-bi", name: "BI 组", line: "bi", popo_owner_id: "u-jiangyu", popo_owner_name: "姜瑜" },
  { id: "team-zt", name: "中台组", line: "ed" },
  { id: "team-ops", name: "中台运维" },
  // BI 运维：BI 组的运维搭档，共用 BI 的发送号；组长胡耀民是所有 BI 群默认的运维负责人
  { id: "team-bi-ops", name: "BI 运维", lead_id: "u-huyaomin", lead_name: "胡耀民", ops_for_team_id: "team-bi", ops_for_team_name: "BI 组" },
  // 开发：只看运营看板，不接群
  { id: "team-dev", name: "开发", is_dev: true },
];
const seen = (minutesAgo: number) => new Date(Date.now() - minutesAgo * 60_000).toISOString();
function member(name: string, username: string, role: Staff["role"], team: Team | null, online: boolean, extra: Partial<Staff> = {}): Staff {
  return { id: `u-${username}`, name, username, role, team, active: true, status: "online", online, last_seen: seen(online ? 0 : 300), open_count: 0, has_password: true, sso_subject: null, ...extra };
}
const STAFF: Staff[] = [
  member("李四", "lisi", "admin", null, true, { email: "lisi@example.com" }),
  member("姜瑜", "jiangyu", "support", TEAMS[0], true, { sso_subject: "jiangyu", email: "jiangyu@example.com" }),
  member("宋奔", "songben", "support", TEAMS[0], false, { status: "away" }),
  member("唐已杰", "tangyijie", "support", TEAMS[1], true, { sso_subject: "wb.tangyijie", email: "wb.tangyijie@mesg.corp.netease.com" }),
  member("陆宣任", "luxuanren", "support", TEAMS[1], false),
  member("胡耀民", "huyaomin", "support", TEAMS[3], true),
  member("林涛", "lintao", "support", TEAMS[3], false),
  member("郭文彬", "guowenbin", "support", TEAMS[2], true),
  member("周明哲", "zhoumingzhe", "developer", TEAMS[4], false, { sso_subject: "zhoumingzhe", last_seen: seen(40) }),
];
// 演示地址后面加 ?as=jiangyu 等，以技术支持的身份看（只看分给自己的群）；?as=zhoumingzhe 以开发的身份看（只有运营看板）
const ME = STAFF.find((x) => x.username === new URLSearchParams(location.search).get("as")) ?? STAFF[0];
// 用网易账号登录过的公司账号：宋奔的公司账号和工作台账号不一样，等管理员绑定
const SSO_ACCOUNTS: SsoAccount[] = [
  { subject: "jiangyu", fullname: "姜瑜", email: "jiangyu@corp.netease.com", staff_id: "u-jiangyu", staff_name: "姜瑜", suggested_staff_id: null, last_login_at: seen(30) },
  { subject: "wb.tangyijie", fullname: "唐已杰", email: "wb.tangyijie@mesg.corp.netease.com", staff_id: "u-tangyijie", staff_name: "唐已杰", suggested_staff_id: null, last_login_at: seen(15) },
  { subject: "songben01", fullname: "宋奔", email: "songben01@corp.netease.com", staff_id: null, staff_name: null, suggested_staff_id: "u-songben", last_login_at: seen(8) },
];
const brief = (name: string) => {
  const s = STAFF.find((x) => x.name === name)!;
  return { id: s.id, name: s.name };
};
const key = (channel: string, groupId: string) => `${channel}:${groupId}`;
/** 处理人：负责的是他自己那个组那一份 */
const hand = (name: string, at = new Date().toISOString()): Handler => {
  const s = STAFF.find((x) => x.name === name)!;
  const t = s.team?.id;
  return {
    id: s.id, name: s.name, team_id: t ?? null, team_name: s.team?.name ?? null,
    side: t === "team-bi" ? "support" : t === "team-bi-ops" ? "ops" : null, assigned_at: at,
  };
};
const teamBrief = (id: string): TeamBrief => {
  const t = TEAMS.find((x) => x.id === id)!;
  return { id: t.id, name: t.name };
};


// 三台发送电脑，各登录一个企业微信号：BI 技术支持号、中台技术支持号（这会儿企业微信弹出了扫码验证）、中台运维号
function agent(id: string, account: string, name: string, team: Team, ready: boolean, extra: Partial<SendAgent> = {}): SendAgent {
  return {
    agent_id: id, account_id: account, account_name: name, account_source: "learned", team_id: team.id, team_name: team.name,
    label: name, online: ready, ready, wecom_ready: ready, detail: ready ? "企业微信已就绪" : null, holder_id: null, holder_name: null,
    last_seen: seen(ready ? 0 : 47), version: "0.9.0", can_scan: true, scan: null, created_at: seen(60 * 24 * 10), ...extra,
  };
}
const AGENTS: SendAgent[] = [
  agent("客服电脑1", "bi-support", "BI技术支持", TEAMS[0], true),
  agent("客服电脑2", "zt-support", "中台技术支持", TEAMS[1], false, {
    online: true,
    holder_id: "u-tangyijie",
    holder_name: "唐已杰",
    last_seen: seen(0),
    detail: "企业微信要扫码验证",
    scan: {
      kind: "verify", note: "企业微信要扫码验证", seq: 1, has_image: true, width: 464, height: 367,
      captured_at: seen(0), since: seen(2), qr: [152, 114, 312, 272], expires_at: new Date(Date.now() + 272_000).toISOString(),
    },
  }),
  agent("客服电脑3", "zt-ops", "中台运维", TEAMS[2], true, { account_source: "admin" }),
];

/** 演示：发送号里还没在工作台聊过的企业微信好友（发起会话里能搜到、能直接发第一句） */
const daysAgo = (d: number, h = 10) => {
  const t = new Date(Date.now() - d * 86400_000);
  t.setHours(h, 12, 0, 0);
  return t.toISOString();
};
type DemoFriend = {
  account: string; ext: string; name: string; corp: string | null; type: "wechat" | "wecom"; added: string;
  customer?: string; candidates?: string[]; groups?: string[];
};
const FRIENDS: DemoFriend[] = [
  { account: "bi-support", ext: "wmDEMOfr01liu00000000000000000000", name: "示例证券-刘工", corp: "示例证券", type: "wechat", added: daysAgo(0, 9),
    customer: "示例证券", groups: ["券商客户-BI+BD 支持群", "证券客户-网易-BD&BI-支持"] },
  { account: "zt-ops", ext: "woDEMOfr02chen0000000000000000000", name: "能源客户-陈主管", corp: "示例能源集团", type: "wecom", added: daysAgo(2),
    customer: "示例能源", groups: ["能源客户-BD 数据中台群"] },
  { account: "bi-support", ext: "wmDEMOfr03zhou0000000000000000000", name: "周经理", corp: null, type: "wechat", added: daysAgo(5),
    candidates: ["示例制造", "示例重工"], groups: ["制造客户-知数交付群", "重工客户-有数项目群"] },
  { account: "zt-ops", ext: "wmDEMOfr04wang0000000000000000000", name: "王总", corp: null, type: "wechat", added: daysAgo(9) },
  { account: "zt-ops", ext: "wmDEMOfr05wang0000000000000000000", name: "王总", corp: null, type: "wechat", added: daysAgo(20),
    customer: "示例山川零售", groups: ["零售客户-有数运维群"] },
  { account: "zt-support", ext: "wmDEMOfr06sun00000000000000000000", name: "物流客户-孙总监", corp: "示例物流", type: "wechat", added: daysAgo(31),
    customer: "示例物流", groups: ["物流客户-有数项目群"] },
];
const friendGid = (f: DemoFriend) => `single:${f.account}:${f.ext}`;
const friendSingle = (f: DemoFriend) => ({
  account_id: f.account,
  account_name: AGENTS.find((a) => a.account_id === f.account)?.account_name ?? f.account,
  contact_name: f.name,
  corp_name: f.corp,
  contact_type: f.type,
});

/** 演示用的「企业微信扫码验证」画面：照真画面的样子画一张，二维码是随机方块（扫不出东西） */
const scanImages = new Map<number, string>();
function demoScanImage(seq: number): string {
  const hit = scanImages.get(seq);
  if (hit) return hit;
  const c = document.createElement("canvas");
  c.width = 464;
  c.height = 367;
  const g = c.getContext("2d")!;
  const bg = g.createLinearGradient(0, 0, 464, 367);
  bg.addColorStop(0, "#f3f5f9");
  bg.addColorStop(1, "#eef1f6");
  g.fillStyle = bg;
  g.fillRect(0, 0, 464, 367);
  g.textAlign = "center";
  g.fillStyle = "#1f2329";
  g.font = "bold 15px sans-serif";
  g.fillText("当前设备环境异常，需通过手机企业微信扫码进行安全验证", 232, 50);
  g.font = "13px sans-serif";
  g.textAlign = "left";
  const count = "04:32 ";
  const rest = "内未完成安全验证，将自动退出登录，再次登录后仍需验证";
  const start = 232 - (g.measureText(count).width + g.measureText(rest).width) / 2;
  g.fillStyle = "#3b7cff";
  g.fillText(count, start, 77);
  g.fillStyle = "#646a73";
  g.fillText(rest, start + g.measureText(count).width, 77);
  g.textAlign = "center";
  g.fillStyle = "#fff";
  g.beginPath();
  g.roundRect(152, 114, 160, 158, 8);
  g.fill();
  // 29×29 的随机方块，三个角放定位块，看着像二维码
  const n = 29;
  const size = 4.6;
  const x0 = 165;
  const y0 = 126;
  let seed = 7 + seq * 131;
  const rand = () => ((seed = (seed * 1103515245 + 12345) % 2147483648) / 2147483648);
  g.fillStyle = "#111";
  const finder = (r: number, col: number) => r < 7 && col < 7;
  for (let r = 0; r < n; r++)
    for (let col = 0; col < n; col++) {
      const inFinder = finder(r, col) || finder(r, n - 1 - col) || finder(n - 1 - r, col);
      if (inFinder) {
        const rr = Math.min(r, n - 1 - r) < 7 ? (r < 7 ? r : n - 1 - r) : r;
        const cc = col < 7 ? col : n - 1 - col;
        const ring = Math.max(Math.abs(rr - 3), Math.abs(cc - 3));
        if (ring === 3 || ring <= 1) g.fillRect(x0 + col * size, y0 + r * size, size, size);
      } else if (rand() < 0.48) g.fillRect(x0 + col * size, y0 + r * size, size, size);
    }
  g.fillStyle = "#f0f1f3";
  g.beginPath();
  g.roundRect(183, 305, 96, 32, 4);
  g.fill();
  g.fillStyle = "#1f2329";
  g.font = "14px sans-serif";
  g.fillText("退出登录", 231, 326);
  const url = c.toDataURL("image/png");
  scanImages.set(seq, url);
  return url;
}

/** 演示：发送程序每几秒传一次新画面 */
function agentsNow(): SendAgent[] {
  for (const a of AGENTS) if (a.scan) a.scan = { ...a.scan, captured_at: seen(0.03) };
  return AGENTS;
}
const SEND_ACCOUNTS = [
  { account_id: "bi-support", name: "BI技术支持", last_seen: seen(3) },
  { account_id: "zt-support", name: "中台技术支持", last_seen: seen(50) },
  { account_id: "zt-ops", name: "中台运维", last_seen: seen(120) },
  { account_id: "lisi", name: "李四", last_seen: seen(200) },
];
// 每个群里有哪几个号（BD 群里三个号都在）
const IN_GROUP: Record<string, string[]> = {
  g1: ["客服电脑1"],
  g4: ["客服电脑1", "客服电脑2", "客服电脑3"],
  g5: ["客服电脑1", "客服电脑2", "客服电脑3"],
  wrOgQ1cDEMO7Fk3a: ["客服电脑1"],
  g10: ["客服电脑1"],
  g11: ["客服电脑1"],
  "single:zt-ops:wmDEMOp3Lm0000000000000000000000": ["客服电脑3"], // 单聊只有这个号
};
const PRIMARY = new Map<string, string>(); // 群:组 → 管理员指定的主号

interface Room {
  group: Group;
  items: InboxItem[];
  outbox: SendTask[];
  ends: ConversationEnd[];
  /** 技术支持主动发起会话的记录 */
  starts?: ConversationStart[];
  takeovers?: ConversationTakeover[];
  /** 技术支持和运维分工：拉人一起处理、AI 转过去的记录 */
  joins?: ConversationJoin[];
  /** 这个群分技术支持和运维（BI 的群） */
  pair?: boolean;
  /** 这个群该各有一人处理的组（群里有哪几组的号；BI 的群再加 BI 运维） */
  teams?: string[];
  /** 单独绑了负责人的组（按任务表绑的）：组 id → 名字 */
  teamOwners?: Record<string, string>;
}

/** BI 的群分技术支持和运维：两边是哪两个组 */
const BI_PAIR = { support: { id: "team-bi", name: "BI 组" }, ops: { id: "team-bi-ops", name: "BI 运维" } };
const sideOfStaff = (id: string | undefined) => {
  const t = STAFF.find((x) => x.id === id)?.team?.id;
  return t === "team-bi" ? "support" : t === "team-bi-ops" ? "ops" : null;
};

/** 演示里的飞书机器人：进了零售客户群（测试群），还进过一个已经被移出的群 */
const FEISHU_BOT = "BI-小易";
function feishuChats(): FeishuChat[] {
  return rooms
    .filter((r) => r.group.channel === "feishu")
    .map((r): FeishuChat => ({
      chat_id: r.group.group_id,
      name: r.group.group_name,
      external: r.group.is_external_group,
      bot_in: true,
      bot_name: FEISHU_BOT,
      receiving: true,
      joined_at: at(8, 2),
      left_at: null,
      last_synced_at: at(9, 40),
      last_error: null,
      message_count: r.group.message_count,
      last_message_at: r.group.last_message_at,
      owner: r.group.owner,
    }))
    .concat({
      chat_id: "oc_left",
      name: "物流客户-知数试用群",
      external: true,
      bot_in: false,
      joined_at: at(8, 5),
      left_at: at(8, 40),
      last_synced_at: at(8, 40),
      last_error: null,
      message_count: 6,
      last_message_at: at(8, 30),
      owner: null,
    }, {
      chat_id: "oc_zt",
      name: "制造客户-中台交流群",
      external: true,
      bot_in: true,
      bot_name: "平台-小帆",
      receiving: false,
      joined_at: at(8, 3),
      left_at: null,
      last_synced_at: null,
      last_error: null,
      message_count: 0,
      last_message_at: null,
      owner: null,
    });
}

/** 演示里工作台的钉钉账号：在制造客户群里，另有一个已经退出的群 */
const DINGTALK_ACCOUNT = "售后小钉";
let dingtalkLogin: DingTalkLogin = { state: "idle", url: null, code: null, started_at: null, error: null };
let dingtalkLoggedIn = true;
function dingtalkChats(): DingTalkChat[] {
  return rooms
    .filter((r) => r.group.channel === "dingtalk")
    .map((r): DingTalkChat => ({
      cid: r.group.group_id,
      name: r.group.group_name,
      external: r.group.is_external_group,
      member_count: 23,
      in_group: true,
      receiving: true,
      joined_at: at(8, 5),
      left_at: null,
      last_synced_at: at(9, 41),
      last_error: null,
      message_count: r.group.message_count,
      last_message_at: r.group.last_message_at,
      owner: null,
    }))
    .concat({
      cid: "cid-old",
      name: "已结项客户-交付群",
      external: true,
      member_count: 12,
      in_group: false,
      joined_at: at(8, 5),
      left_at: at(8, 30),
      last_synced_at: at(8, 30),
      last_error: null,
      message_count: 0,
      last_message_at: null,
      owner: null,
    });
}

/** 演示里的泡泡公用账号：一个研发内部群收全部消息（测试群），一个群已暂停，还有同事私聊它 */
const POPO_ACCOUNT = "有数支持";
function popoChats(): PopoChats {
  const groups = rooms.filter((r) => r.group.channel === "popo" && !r.group.group_id.startsWith("p2p:"));
  const p2p = rooms.filter((r) => r.group.channel === "popo" && r.group.group_id.startsWith("p2p:"));
  return {
    groups: groups
      .map((r) => ({
        group_id: r.group.group_id,
        name: r.group.group_name,
        receiving: true,
        all_messages: true,
        test_send: true,
        message_count: r.group.message_count,
        last_message_at: r.group.last_message_at,
        first_seen_at: at(8, 10),
        last_error: null,
        owner: r.group.owner,
      }))
      .concat({
        group_id: "6820417",
        name: null,
        receiving: false,
        all_messages: false,
        test_send: false,
        message_count: 3,
        last_message_at: at(8, 20),
        first_seen_at: at(8, 15),
        last_error: null,
        owner: null,
      }),
    p2p: { count: p2p.length, last_message_at: p2p[0]?.group.last_message_at ?? null },
  };
}

/** 由谁发：企业微信按组选发送号，飞书是机器人，钉钉、泡泡是工作台用的账号 */
function senderFor(r: Room, agentId: unknown) {
  if (r.group.channel === "feishu") return { agent_id: "feishu-bot", label: `飞书机器人（${FEISHU_BOT}）` };
  if (r.group.channel === "dingtalk") return { agent_id: "dingtalk-account", label: `钉钉账号（${DINGTALK_ACCOUNT}）` };
  if (r.group.channel === "popo") return { agent_id: "popo-bot", label: `泡泡账号（${POPO_ACCOUNT}）` };
  return r.group.channel === "wecom" ? routeFor(r.group.group_id, agentId) : null;
}

function room(channel: Channel, id: string, name: string | null, external: boolean, total: number): Room {
  return {
    group: {
      channel,
      group_id: id,
      group_name: name,
      is_external_group: external,
      last_message_at: at(8, 0),
      last_content: "",
      message_count: total,
      pending_count: 0,
      owner: null,
      handlers: [],
      conversation_open: false,
    },
    items: [],
    outbox: [],
    ends: [],
  };
}

/** 演示里的客户：群里的昵称和来源。没列出的客户模拟查不到昵称的情况。 */
const PEOPLE: Record<string, [name: string, kind: SenderKind]> = {
  x9Kq: ["银行-王磊", "wecom"],
  p3Lm: ["sln", "wechat"],
  t7Wd: ["赵敏", "external"],
  k2Rn: ["孙经理", "external"],
  h5Bz: ["周婷", "external"],
  q8Fs: ["券商_陈伟", "wechat"],
  jJ0x: ["姜姜不吃姜", "wechat"], // 同事的个人微信，按我方处理
  b7Tn: ["CJQ", "wechat"],
  m4Qe: ["证券_赵敏", "wechat"],
  m4Sk: ["用户481061", "external"], // 飞书跨企业、对方企业不让应用看姓名：只给打码名
  lina06: ["李娜", "corp"], // 泡泡：管理员填过真名的同事
  zhangwei03: ["zhangwei03", "corp"], // 泡泡只给邮箱，没填真名的同事显示邮箱前缀
};
const ID_PREFIX: Record<SenderKind, string> = { wechat: "wm", wecom: "wo", external: "ou_", internal: "", corp: "" };

function say(r: Room, customer: string | null, h: number, m: number, content: string, extra: Partial<Message> = {}): Message {
  const id = `m${++seq}`;
  const [name, kind]: [string | null, SenderKind] = customer ? PEOPLE[customer] ?? [null, "wechat"] : ["李四", "internal"];
  const message: Message = {
    id,
    channel: r.group.channel,
    external_id: `e${id}`,
    group_id: r.group.group_id,
    group_name: r.group.group_name,
    is_external_group: r.group.is_external_group,
    sender_id: customer ? (kind === "corp" ? `${customer}@corp.netease.com` : `${ID_PREFIX[kind]}DEMO${customer}0000000000000000000000`) : "lisi",
    sender_name: name,
    msg_type: "text",
    content,
    sent_at: at(h, m),
    received_at: at(h, m),
    from_customer: !!customer,
    sender_kind: kind,
    attachment: null,
    media_error: null,
    ...extra,
  };
  r.items.push({ message, suggestion: null });
  return message;
}

function kn(
  ref: string, kind: string, branch: string, title: string, cited: boolean, url: string | null, card_status: string | null = null,
): KnowledgeRef {
  return { ref, kind, branch, title, source_id: `${ref}.md`, url, card_status, snippet: "", cited };
}

function suggest(r: Room, m: Message, status: Suggestion["status"], more: Partial<Suggestion> = {}) {
  const item = r.items.find((i) => i.message.id === m.id)!;
  item.suggestion = {
    id: `s-${m.id}`,
    message_id: m.id,
    status,
    content: null,
    can_answer: null,
    confidence: null,
    reason: null,
    model: "demo",
    error: null,
    knowledge: [],
    knowledge_error: null,
    final_content: null,
    delivery: null,
    send_status: null,
    send_error: null,
    sent_at: null,
    note: null,
    handled_by: null,
    handled_at: null,
    ...more,
  };
}

const SCREENSHOT = `<svg xmlns="http://www.w3.org/2000/svg" width="560" height="340" viewBox="0 0 560 340">
<rect width="560" height="340" fill="#fff"/><rect width="560" height="44" fill="#2f6bff"/>
<text x="20" y="28" font-family="sans-serif" font-size="15" fill="#fff">有数 · 报表中心</text>
<rect x="40" y="76" width="480" height="220" fill="#fff" stroke="#d9dce3"/>
<text x="64" y="118" font-family="sans-serif" font-size="14" fill="#e5484d">导出失败：请求超时 (504)</text>
<text x="64" y="150" font-family="sans-serif" font-size="13" fill="#333">报表：2026 年 Q3 网点经营日报</text>
<circle cx="280" cy="220" r="22" fill="none" stroke="#2f6bff" stroke-width="4" stroke-dasharray="100 40"/></svg>`;

// 第二张图：竖版的手机截图，看大图时可以左右切换
const PHONE_SHOT = `<svg xmlns="http://www.w3.org/2000/svg" width="720" height="1280" viewBox="0 0 720 1280">
<rect width="720" height="1280" fill="#f4f6fb"/><rect width="720" height="120" fill="#2f6bff"/>
<text x="40" y="78" font-family="sans-serif" font-size="34" fill="#fff">有数 · 移动看板</text>
<rect x="40" y="170" width="640" height="300" rx="20" fill="#fff"/>
<text x="72" y="230" font-family="sans-serif" font-size="28" fill="#333">本月销售额</text>
<text x="72" y="300" font-family="sans-serif" font-size="56" font-weight="700" fill="#17171c">--</text>
<text x="72" y="360" font-family="sans-serif" font-size="24" fill="#d63c3c">数据加载失败，请稍后重试</text>
<rect x="40" y="510" width="640" height="520" rx="20" fill="#fff"/>
<polyline points="80,960 180,880 280,910 380,800 480,830 580,700 640,720" fill="none" stroke="#c7cbd6" stroke-width="6"/>
</svg>`;

/** 帮助文档里的截图（演示用的示意图）：建议卡上的「文档截图」，点采纳会一起带上 */
function docShot(title: string, lines: string[]): string {
  const rows = lines.map((t, i) => `<text x="40" y="${118 + i * 34}" font-family="sans-serif" font-size="15" fill="#333">${t}</text>`).join("");
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="640" height="360" viewBox="0 0 640 360">
<rect width="640" height="360" fill="#f7f8fa"/><rect width="640" height="48" fill="#fff" stroke="#e3e5ea"/>
<text x="20" y="30" font-family="sans-serif" font-size="15" fill="#2f6bff">${title}</text>
<rect x="24" y="72" width="592" height="260" fill="#fff" stroke="#d9dce3"/>${rows}</svg>`;
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}
const DOC_SHOTS = [
  docShot("消息中心 · 导出任务", ["2026 年 Q3 网点经营日报.xlsx　　排队中", "门店销售明细.xlsx　　　　　　　排队中", "点「查看排队原因」看前面还有几个任务"]),
  docShot("系统设置 · 导出服务", ["导出服务状态：运行中", "同时导出上限：5 个任务", "排队超过 10 分钟请检查导出服务日志"]),
];

/** 附件内容：演示里图片、文件都放在内存里。 */
const files = new Map<string, string>([
  ["demo-img", `data:image/svg+xml;charset=utf-8,${encodeURIComponent(SCREENSHOT)}`],
  ["demo-img2", `data:image/svg+xml;charset=utf-8,${encodeURIComponent(PHONE_SHOT)}`],
  ["demo-log", `data:text/plain;charset=utf-8,${encodeURIComponent("2026-11-19 10:07:12 ERROR export timeout (504)\n")}`],
  ...["demo-xlsx", "demo-docx", "demo-zip"].map((id): [string, string] => [id, `data:text/plain;charset=utf-8,${encodeURIComponent("演示文件")}`]),
]);

const candidates: Candidate[] = [];

function demoCandidate(r: Room, m: Message) {
  const s = r.items.find((i) => i.message.id === m.id)!.suggestion!;
  const c: Candidate = {
    id: `c-${m.id}`,
    suggestion_id: s.id,
    status: "proposed",
    title: "测试环境许可证快到期怎么续",
    question: "测试环境的许可证快到期了，怎么续期？",
    answer: "在「系统设置 → 许可证」里上传新的许可证文件，替换后重启服务即可生效。新的许可证文件由我们发到您的邮箱。",
    branch: "通用",
    kind: "how_to",
    module: "许可证",
    reason: "许可证续期的做法，别的客户也会问",
    customer_question: m.content,
    customer_reply: s.final_content ?? "",
    ai_suggestion: s.content,
    group_name: r.group.group_name,
    author: s.handled_by,
    confirmed_by: null,
    confirmed_at: null,
    reviewer: null,
    reviewed_at: null,
    review_note: null,
    updated_by: null,
    card_id: null,
    synced_version: null,
    synced_status: null,
    synced_at: null,
    created_at: at(8, 41),
    auto_state: "observing",
    auto_flags: null,
    auto_note: "续期做法是产品通用操作，不涉及这个客户的环境",
    auto_related: null,
    auto_due_at: at(10, 41),
    assignee: "姜瑜",
    channel: r.group.channel,
    group_id: r.group.group_id,
    message_id: m.id,
  };
  candidates.push(c);
  s.candidate = { id: c.id, status: c.status, question: c.question, auto_state: c.auto_state, auto_due_at: c.auto_due_at };
  candidates.push(...otherCandidates(c));
}

/** 知识库里其他几种情况：转人工的、自动收录的、被纠正下架的、重复不收的 */
function otherCandidates(base: Candidate): Candidate[] {
  const day = (days: number, h: number, mi = 0) => {
    const d = new Date();
    d.setDate(d.getDate() - days);
    d.setHours(h, mi, 0, 0);
    return d.toISOString();
  };
  const mk = (id: string, extra: Partial<Candidate>): Candidate => ({
    ...base, id, suggestion_id: `s-${id}`, channel: "wecom", group_id: "g-old", message_id: null,
    auto_due_at: null, auto_note: null, auto_flags: null, auto_related: null, card_id: null, ...extra,
  });
  return [
    mk("c-flag1", {
      status: "pending", auto_state: "manual", auto_flags: ["customer_specific"],
      auto_note: "答案里的办法是给这个客户临时打的补丁，标准版本里没有这个开关",
      title: "数据集同步卡住怎么处理", question: "数据集同步一直卡在 99% 怎么办？",
      answer: "在数据集设置里打开「跳过异常分区」，再重新同步一次即可。", branch: "有数", kind: "troubleshoot", module: "数据集",
      reason: "同步卡住是常见问题", customer_question: "我们的数据集同步一直卡在 99%，昨天到现在都没好",
      customer_reply: "我们给您环境打了个补丁，数据集设置里多了「跳过异常分区」，打开后重新同步就行。",
      ai_suggestion: "您好，请提供一下数据集名称，我们查一下同步日志。", group_name: "能源客户-有数项目群", author: "姜瑜", assignee: "姜瑜",
      created_at: day(0, 9, 20),
    }),
    mk("c-flag2", {
      status: "pending", auto_state: "manual", auto_flags: ["conflict"],
      auto_note: "已有纠错卡说要在报表页导出，这次回复说要到任务中心导出，做法不一样，可能是新版本改了",
      auto_related: { kind: "card", id: "bi-verified-1203", relation: "conflict", title: "报表导出 Excel 一直转圈",
        answer: "大数据量导出请在报表页右上角选择「后台导出」，完成后在消息中心下载。" },
      title: "大数据量报表怎么导出", question: "报表数据量很大，导出一直转圈怎么办？",
      answer: "8.3 版本起大数据量导出统一放到「任务中心」：在报表页点导出后到任务中心查看进度并下载。", branch: "有数",
      kind: "how_to", module: "报表导出", reason: "导出问题很多客户都会遇到",
      customer_question: "导出报表一直转圈，十几万行", customer_reply: "8.3 之后大数据量导出都在任务中心了，您点完导出到任务中心下载就行。",
      ai_suggestion: "您好，请在报表页右上角选择后台导出，完成后在消息中心下载。", group_name: "零售客户-有数运维群", author: "宋奔", assignee: "宋奔",
      created_at: day(0, 8, 5),
    }),
    mk("c-flag3", {
      status: "pending", auto_state: "manual", auto_flags: ["still_asking"],
      auto_note: "客户后续还在追问：客户说按步骤重跑后任务还是卡在「等待资源」",
      title: "离线任务一直等待资源", question: "离线任务一直显示「等待资源」怎么办？",
      answer: "到「运维中心 → 资源组」看任务所在资源组的队列，排队多时可以临时调高任务优先级，或换到空闲的资源组。",
      branch: "数据中台", kind: "troubleshoot", module: "离线开发", reason: "排查思路是通用的",
      customer_question: "我们的离线任务从早上起一直等待资源", customer_reply: "到运维中心-资源组看下队列，排队多的话先把任务优先级调高。",
      ai_suggestion: null, group_name: "券商客户-BI+BD 支持群", author: "唐已杰", assignee: "唐已杰",
      created_at: day(0, 10, 12),
    }),
    mk("c-flag4", {
      status: "pending", auto_state: "manual", auto_flags: ["sensitive"],
      auto_note: "答案里带了客户的内网地址；敏感信息：IP 地址",
      title: "看板加载慢", question: "大屏看板加载很慢怎么排查？",
      answer: "先打开 http://10.20.3.15:8080/monitor 看查询耗时，再检查数据集是否开启了缓存。",
      branch: "有数", kind: "troubleshoot", module: "大屏", reason: "加载慢很多客户会遇到",
      customer_question: "大屏打开要一分钟", customer_reply: "您先打开 10.20.3.15:8080/monitor 看下查询耗时，我们一起排查。",
      ai_suggestion: null, group_name: "券商客户-BI+BD 支持群", author: "姜瑜", assignee: "陆宣任", assignee_id: "u-luxuanren",
      review_assigned_by: "姜瑜", review_assigned_at: day(0, 10, 2),
      created_at: day(0, 9, 48),
    }),
    mk("c-flag5", {
      status: "pending", auto_state: "manual", auto_flags: ["messy", "unsure"],
      auto_note: "技术支持前面先说不支持，后来又改口说可以用定时推送实现",
      title: "报表定时发邮件", question: "报表能定时发到邮箱吗？",
      answer: "可以，在报表的「订阅」里设置推送时间和收件人。",
      branch: "有数", kind: "how_to", module: "订阅推送", reason: "通用功能",
      customer_question: "报表能每天早上自动发到我邮箱吗", customer_reply: "可以的，报表右上角订阅里设推送时间和收件人。",
      ai_suggestion: null, group_name: "制造客户-知数交付群", author: "唐已杰", assignee: "唐已杰",
      created_at: day(1, 16, 20),
    }),
    mk("c-auto1", {
      status: "approved", auto_state: "auto", reviewer: "AI 自动收录", reviewed_at: day(0, 11, 2),
      auto_note: "客户确认解决了，AI 自动收录（客户回复「好了，谢谢」）；看板公开分享是产品通用功能",
      card_id: "bi-verified-wb-auto1", synced_status: "confirmed", synced_at: day(0, 18, 30),
      title: "看板分享给外部人员怎么设置", question: "看板怎么分享给没有账号的外部人员看？",
      answer: "在看板右上角「分享」里打开「公开链接」，可以设置访问密码和有效期，外部人员凭链接就能查看。", branch: "有数",
      kind: "how_to", module: "看板分享", reason: "分享看板是通用操作",
      customer_question: "看板能发给我们领导看吗，他没账号", customer_reply: "可以的，看板右上角分享里打开公开链接，可以加访问密码和有效期。",
      ai_suggestion: "您好，需要先给领导开通账号才能查看。", group_name: "制造客户-有数项目群", author: "姜瑜",
      created_at: day(1, 9, 2),
    }),
    mk("c-human1", {
      status: "approved", auto_state: "manual", reviewer: "唐已杰", reviewed_at: day(2, 15, 40),
      card_id: null, title: "智能问数按部门限制数据", question: "智能问数怎么按部门限制能查的数据？",
      answer: "在数据集上配置行权限（按部门字段），智能问数查询时会自动带上当前用户的行权限。", branch: "知数", kind: "how_to",
      module: "权限管理", reason: "权限配置是通用问题", customer_question: "智能问数能不能限制只查自己部门的数据？",
      customer_reply: "可以的，在数据集上配置行权限（按部门字段），智能问数查询时会自动带上当前用户的行权限。",
      ai_suggestion: "您好，智能问数目前不支持按部门限制。", group_name: "保险客户-知数交付群", author: "宋奔", created_at: day(2, 11, 12),
    }),
    mk("c-retired1", {
      status: "retired", auto_state: "auto", reviewer: "AI 自动收录", reviewed_at: day(3, 10, 0), updated_by: "AI 自动下架",
      review_note: "唐已杰 回复同类问题时和这条对不上，自动下架：新版本里离线任务重跑要在运维中心操作，不在任务详情页",
      title: "离线任务怎么重跑", question: "离线任务失败了怎么重跑？", answer: "在任务详情页点「重跑」即可。",
      branch: "数据中台", kind: "how_to", module: "离线开发", reason: "", customer_question: "任务失败了能重跑吗",
      customer_reply: "任务详情页点重跑就行", ai_suggestion: null, group_name: "BD-证券客户-支持群", author: "陆宣任",
      created_at: day(4, 14, 0),
    }),
    mk("c-dup1", {
      status: "not_general", auto_state: "duplicate", auto_note: "和已收录的「看板怎么分享给没有账号的外部人员看？」重复，不再收录",
      auto_related: { kind: "workbench", id: "c-auto1", relation: "same", title: "看板怎么分享给没有账号的外部人员看？",
        answer: "在看板右上角「分享」里打开「公开链接」，可以设置访问密码和有效期，外部人员凭链接就能查看。" },
      title: "看板公开分享", question: "看板能分享给外部的人吗？", answer: "看板右上角分享里打开公开链接即可。", branch: "有数",
      kind: "how_to", module: "看板分享", reason: "分享看板是通用操作", customer_question: "看板能给外面的人看吗",
      customer_reply: "分享里打开公开链接就可以", ai_suggestion: null, group_name: "物流客户-有数项目群", author: "姜瑜",
      created_at: day(0, 7, 30),
    }),
  ];
}

/** 待补知识：演示群里 AI 没答上的，加上几条早些天的 */
function demoGaps(): Gap[] {
  const out: Gap[] = [];
  for (const r of rooms)
    for (const { message: m, suggestion: s } of r.items) {
      if (!s?.missed || s.status === "merged") continue;
      const c = s.candidate;
      out.push({
        suggestion_id: s.id, message_id: m.id, channel: r.group.channel, group_id: r.group.group_id,
        group_name: r.group.group_name, customer_text: m.content, question: s.question ?? null,
        ai_suggestion: s.content, can_answer: s.can_answer, ai_reason: s.reason,
        knowledge_found: s.knowledge.length, knowledge_cited: s.knowledge.filter((k) => k.cited).length,
        knowledge_problem: s.knowledge_error ?? s.knowledge_note ?? null, status: s.status,
        final_content: s.final_content, handled_by: s.handled_by, note: s.note,
        missed: s.missed, missed_by: s.missed_by ?? null, missed_at: s.missed_at ?? m.sent_at, candidate: c ?? null,
        confidence: s.confidence, unused_reason: s.unused_reason ?? null, reply_kind: "answer",
        state: c?.status === "approved" ? "filled" : s.status === "dismissed" || c?.status === "not_general" || c?.status === "declined" ? "skipped" : "todo",
      });
    }
  const older = (days: number, h: number) => {
    const d = new Date();
    d.setDate(d.getDate() - days);
    d.setHours(h, 12, 0, 0);
    return d.toISOString();
  };
  const base = { channel: "wecom" as const, group_id: "g-old", ai_reason: null, knowledge_problem: null, note: null, can_answer: false };
  out.push(
    {
      ...base, suggestion_id: "s-old1", message_id: "m-old1", group_name: "物流客户-有数项目群",
      customer_text: "大屏轮播的时候图表会闪一下，能关掉动画吗？", question: "大屏轮播切换时图表闪烁，怎么关闭切换动画？",
      ai_suggestion: "您好，麻烦提供一下大屏链接和浏览器版本，我们看一下。", knowledge_found: 4, knowledge_cited: 0,
      status: "ready", final_content: null, handled_by: null, missed: "transfer", missed_by: "宋奔", missed_at: older(1, 16),
      candidate: null, state: "todo",
    },
    {
      ...base, suggestion_id: "s-old2", message_id: "m-old2", group_name: "保险客户-知数交付群",
      customer_text: "智能问数能不能限制只查自己部门的数据？", question: "智能问数怎么按部门做数据权限？",
      ai_suggestion: "您好，智能问数目前不支持按部门限制。", knowledge_found: 2, knowledge_cited: 1,
      status: "edited", final_content: "可以的，在数据集上配置行权限（按部门字段），智能问数查询时会自动带上当前用户的行权限。",
      handled_by: "唐已杰", missed: "rewritten", missed_by: "唐已杰", missed_at: older(2, 11), confidence: "high", unused_reason: "wrong",
      candidate: { id: "c-old2", status: "approved", question: "智能问数怎么按部门限制能查的数据？" }, state: "filled",
    },
    {
      ...base, suggestion_id: "s-old3", message_id: "m-old3", group_name: "制造客户-知数交付群",
      customer_text: "昨天那个任务帮忙重跑一下", question: null, ai_suggestion: null, knowledge_found: 0, knowledge_cited: 0,
      knowledge_problem: "这条是办事请求，没查知识库", status: "edited", final_content: "已经帮您重跑了，跑完了您看下。",
      handled_by: "姜瑜", missed: "own", missed_by: "姜瑜", missed_at: older(3, 10),
      candidate: { id: "c-old3", status: "not_general", question: "" }, state: "skipped",
    },
  );
  return out.sort((a, b) => b.missed_at.localeCompare(a.missed_at));
}

const chats = new Map<string, ChatTurn[]>();
const harvested = new Set<string>();
const blindItems = [
  {
    id: "b1", week: "2026-12-14", group_name: "有数", line: "bi", products: ["bi"], verdict: null as string | null, note: null as string | null,
    customer_text: "报表里的环比，选了按天之后是跟前一天比还是跟上个月同一天比？",
    history: [{ role: "客户", content: "我们在做经营日报" }, { role: "我方", content: "好的，有问题随时说" }],
    content: "选了按天，环比就是和前一天比，不用改配置。如果想和上个月同一天比，要用「同比」里的「月同比」。",
    short_reply: "选了按天，环比就是和前一天比，不用改配置",
    knowledge_titles: ["有数 · 快速计算：同比环比"],
  },
  {
    id: "b2", week: "2026-12-14", group_name: "数据中台", line: "ed", products: ["ed"], verdict: null as string | null, note: null as string | null,
    customer_text: "离线任务补数据一直显示运行中，实例日志里没有输出，怎么回事？",
    history: [],
    content: "补数据一直运行中、日志没输出，多半是资源组排队还没拿到资源。麻烦发一下实例 ID，我这边看下调度队列。",
    short_reply: "多半是资源组排队，麻烦发下实例 ID，我看下调度队列",
    knowledge_titles: [] as string[],
  },
  {
    // 泡泡 #86：认不出是哪个产品（回这条的人也没分组）
    id: "b3", week: "2026-12-14", group_name: "混合或未识别", line: null as string | null, products: [] as string[],
    verdict: null as string | null, note: null as string | null,
    customer_text: "录屏发你们了，权限那块还是不对",
    history: [],
    content: "收到录屏，我们看下权限配置，稍后回复您。",
    short_reply: null as string | null,
    knowledge_titles: [] as string[],
  },
];
let blindMoved = new Set<string>();

function demoStats(): AdoptionRow[] {
  const row = (operator: string, v: Partial<AdoptionRow>): AdoptionRow => ({
    operator, replied: 0, exact: 0, minor: 0, major: 0, unused: 0, via_chat: 0, missed: 0, dismissed: 0,
    knowledge_submitted: 0, knowledge_approved: 0, reviews: 0, ...v,
  });
  return [
    row("李四", { replied: 24, answers: 15, adopted: 11, ack: 4, hold: 2, ask: 2, late: 1, exact: 7, minor: 4, major: 2, unused: 2, via_chat: 3, missed: 3, dismissed: 2, knowledge_submitted: 2, knowledge_approved: 1, reviews: 1 }),
    row("姜瑜", { replied: 16, answers: 9, adopted: 5, ack: 3, hold: 1, ask: 1, late: 2, exact: 3, minor: 2, major: 2, unused: 2, via_chat: 1, missed: 4, knowledge_submitted: 1, reviews: 2 }),
    row("AI", { dismissed: 7, answers: 0, adopted: 0 }),
  ];
}

function build(): Room[] {
  const bank = room("wecom", "g1", "银行客户-有数项目群", true, 65);
  let m = say(bank, "x9Kq", 9, 58, "下周三我们准备升级到 6.2，有什么需要注意的吗？");
  suggest(bank, m, "adopted", { handled_by: "李四" });
  say(bank, null, 10, 1, "升级前建议先备份元数据库，6.2 的权限模型有调整，升级说明我稍后发群里。");
  m = say(bank, "x9Kq", 10, 3, "好的，升级前提醒我们一下");
  suggest(bank, m, "closed", { handled_by: "李四" });
  bank.ends.push({ id: "end-demo-1", ended_by: "李四", ended_at: at(10, 4), closed_count: 1 });
  say(bank, "p3Lm", 10, 5, "[图片]", {
    msg_type: "image",
    attachment: {
      id: "demo-img", filename: "截图.png", mime: "image/png", size: 182000, extract_status: "done",
      extracted_text: "导出 Excel\n报表名称：浙江分行经营日报\n导出失败：Export timeout, please retry later (code 50012)\n重试　取消\n\n说明：有数 BI 报表页面的导出弹窗，导出 Excel 时提示超时失败。",
    },
  });
  say(bank, null, 10, 6, "收到，我看一下。方便把导出报错的日志也发一下吗？");
  say(bank, "p3Lm", 10, 8, "[文件] 导出报错日志.txt", {
    msg_type: "file",
    attachment: {
      id: "demo-log", filename: "导出报错日志.txt", mime: "text/plain", size: 2100, extract_status: "done",
      extracted_text: "2026-06-02 10:07:41 ERROR ExportTask - export failed: timeout after 300s\n2026-06-02 10:07:41 ERROR ExportTask - rows=1203554, sheet=日报明细",
    },
  });
  say(bank, "x9Kq", 10, 8, "[文件] 浙江分行经营日报-BI报表.xlsx", {
    msg_type: "file",
    attachment: {
      id: "demo-xlsx", filename: "浙江分行经营日报-BI报表.xlsx", mime: "application/vnd.ms-excel", size: 99_300,
      extract_status: "done", extracted_text: "日报：8行×4列\n日期 | 分行 | 存款余额 | 贷款余额\n2026-06-01 | 杭州 | 1203.5 | 980.2",
    },
  });
  say(bank, "x9Kq", 10, 8, "[文件] 6.2 升级方案.docx", {
    msg_type: "file",
    attachment: {
      id: "demo-docx", filename: "6.2 升级方案.docx", mime: "application/msword", size: 204_800,
      extract_status: "skipped", extract_error: "暂不支持 doc 老格式",
    },
  });
  say(bank, "p3Lm", 10, 9, "[文件] 6231416b-e7b9-424f-a3c3-47c21ba522c3.zip", {
    msg_type: "file",
    attachment: { id: "demo-zip", filename: "6231416b-e7b9-424f-a3c3-47c21ba522c3.zip", mime: "application/zip", size: 19_503_000 },
  });
  say(bank, "p3Lm", 10, 9, "[图片]", {
    msg_type: "image",
    attachment: { id: "demo-img2", filename: "手机看板截图.png", mime: "image/png", size: 96_000, extract_status: "pending" },
  });
  say(bank, "p3Lm", 10, 9, "[文件] 元数据库全量备份.tar.gz", {
    msg_type: "file",
    media_error: "文件超过 20MB，未下载，请到企业微信里查看",
  });
  m = say(bank, "p3Lm", 10, 9, "你好，报表导出一直转圈怎么办？日志发上面了");
  suggest(bank, m, "adopted", {
    handled_by: "李四",
    content:
      "您好，从日志看是导出请求超时（504）。这张报表数据量较大，建议先在「导出设置」里把导出方式改成「后台导出」，导出完成后会在消息中心提醒您下载。",
    final_content:
      "您好，从日志看是导出请求超时（504）。这张报表数据量较大，建议先在「导出设置」里把导出方式改成「后台导出」，导出完成后会在消息中心提醒您下载。",
    adoption: "exact",
  });
  say(bank, null, 10, 11, "@sln 您好，从日志看是导出请求超时（504）。这张报表数据量较大，建议先在「导出设置」里把导出方式改成「后台导出」，导出完成后会在消息中心提醒您下载。");
  // 隔了一阵客户先问了一句（单独一轮），后面又接着说：AI 看是同一件事，并到最新一条（待回复只剩一项）
  const early = say(bank, "p3Lm", 10, 15, "后台导出在哪里改？没找到这个设置");
  // 客户接着连发两句追问：两句并成一轮，AI 只写一条建议，先把追问补全成完整的问题再查知识
  // 客户在微信里引用了上面那条回复再追问（会话存档里引用拼在前面，页面上显示成回复加下面一块引用）
  const first = say(
    bank,
    "p3Lm",
    10,
    24,
    "「李四：@sln 您好，从日志看是导出请求超时（504）。这张报表数据量较大，建议先在「导出设置」里把导出方式改成「后台导出」…」\n- - - - - - - - - - - - - - -\n改成后台导出了，还是不行",
  );
  m = say(bank, "p3Lm", 10, 24, "消息中心里一直显示排队中，等了十几分钟了");
  suggest(bank, first, "merged", { merged_into: `s-${m.id}` });
  suggest(bank, early, "merged", {
    merged_into: `s-${m.id}`,
    content: "您好，在报表右上角「导出」旁边的设置里，把导出方式改成「后台导出」即可。",
    fold_note: "客户先问后台导出在哪里改，后面已经改好并接着反馈排队，是同一件事",
  });
  suggest(bank, m, "ready", {
    covers: [first.id, m.id],
    question: "报表导出超时（504），改成后台导出后，消息中心里的导出任务一直排队中，十几分钟没有完成",
    content:
      "您好，改成后台导出后一直排队，一般是导出任务队列被占满，或者导出服务没有正常运行。麻烦您确认一下：同一时间是否还有其他同事在批量导出？我们这边同时查一下导出服务的状态，有结果马上告诉您。",
    short_reply: "一直排队多半是导出队列满了，同一时间还有别人在批量导出吗？",
    can_answer: true,
    confidence: "medium",
    reason: "前面已经让客户改成后台导出，客户反馈任务一直排队，FAQ 里有后台导出排队的排查办法",
    images: [
      { url: DOC_SHOTS[0], section: "查看导出任务排队情况", ref: "K1", doc_title: "后台导出任务一直排队中的排查方法", doc_url: "https://study.sf.163.com/documents/read/privatization/bgdc03" },
      { url: DOC_SHOTS[1], section: "检查导出服务", ref: "K1", doc_title: "后台导出任务一直排队中的排查方法", doc_url: "https://study.sf.163.com/documents/read/privatization/bgdc03" },
    ],
    knowledge: [
      kn("K1", "faq", "有数", "后台导出任务一直排队中的排查方法", true, "https://study.sf.163.com/documents/read/privatization/bgdc03"),
      kn("K2", "manual", "有数", "导出", false, "https://study.sf.163.com/documents/read/manual/daochu.md"),
      kn("K3", "card", "有数", "表格勾选显示序号后，导出不会带出序号", false, null, "draft"),
    ],
  });

  const factory = room("dingtalk", "g2", "制造客户-知数交付群", true, 212);
  say(factory, "t7Wd", 9, 40, "我们这边新来了两位同事，账号已经建好了");
  // 客户在钉钉里对我们的回复点了表情（钉钉给的是名字，"OK" 就是 👌）：只显示，不算客户回复
  say(factory, null, 9, 42, "好的，有问题随时在群里说", {
    reactions: [
      { emoji: "OK", users: [PEOPLE.t7Wd[0] ?? "客户"], count: 1 },
      { emoji: "收到", users: [], count: 2 },
    ],
  });
  // 泡泡 #89：客户引用我方发的图片。钉钉带了引用的是哪一条，引用块直接带那张图，点了跳过去
  const factoryPic = say(factory, null, 9, 43, "[图片]", {
    msg_type: "image",
    attachment: { id: "demo-img", filename: "授权步骤.png", mime: "image/png", size: 182000 },
  });
  say(factory, "t7Wd", 9, 45, "「李四：[图片]」\n- - - - - - - - - - - - - - -\n这个还是有问题", {
    quoted_id: factoryPic.id,
    quoted_attachment: factoryPic.attachment,
  });
  m = say(factory, "t7Wd", 9, 47, "新同事看不到看板，是不是权限没开？");
  suggest(factory, m, "ready", {
    content:
      "您好，新账号默认没有看板的查看权限。请管理员在「权限管理 → 资源授权」里，把对应看板授权给这两位同事或他们所在的角色，授权后重新登录即可看到。",
    short_reply: "新账号要单独授权看板，管理员在「权限管理 → 资源授权」里开一下就行",
    can_answer: true,
    confidence: "medium",
    reason: "纠错卡写明新账号要单独授权看板（卡片还是草稿）",
    knowledge: [kn("K1", "card", "知数", "新账号看不到看板：需要给账号或角色授权", true, null, "draft")],
  });
  // 客户只是说自己去处理：AI 判断可能不用回复（话不短，没有自动标掉），建议卡上「无需回复」成了主按钮
  m = say(factory, "t7Wd", 9, 58, "好的，那我先让管理员下午统一给新同事开一下权限，弄完了再跟你们说");
  suggest(factory, m, "ready", {
    content: "好的，开完权限后让新同事重新登录就能看到，有问题随时找我们。",
    can_answer: true,
    confidence: "high",
    needs_reply: false,
    reason: "客户只是告知自己会去处理，暂时不需要回复",
    knowledge_note: "寒暄、确认类消息，没查知识库",
  });

  const retail = room("feishu", "g3", "零售客户-有数运维群", true, 98);
  m = say(retail, "k2Rn", 9, 20, "昨天的数据和系统对不上，麻烦看下");
  suggest(retail, m, "edited", {
    content: "您好，这个问题我们需要技术同事确认一下，稍后回复您。",
    can_answer: false,
    confidence: "low",
    reason: "涉及数据核对，资料里没有对应的排查办法",
    final_content: "您好，我们核对了昨天的同步任务，有一张表同步超时没跑完，已经重新跑过，现在数据对上了，您刷新看下。",
    adoption: "unused",
    handled_by: "姜瑜",
    missed: "own",
    missed_by: "姜瑜",
    missed_at: at(9, 26),
  });
  say(retail, "m4Sk", 9, 28, "这个是同步任务超时，我刚帮你们重跑了一次");
  m = say(retail, "k2Rn", 9, 31, "另外大屏今天早上打开特别慢");
  suggest(retail, m, "generating", { updated_at: new Date(Date.now() - 12_000).toISOString() });
  m = say(retail, "h5Bz", 9, 35, "定时邮件今天没收到，是不是任务挂了？");
  suggest(retail, m, "ready", {
    content: "您好，定时邮件没收到一般是邮件服务或任务调度的问题，麻烦告诉我们是哪个订阅任务，我们查一下发送记录。",
    can_answer: false,
    confidence: "low",
    reason: "查到的资料讲的是订阅设置，和任务没发出不是一回事",
    ticket_hint: "资料里没有任务没发出的排查办法，要上客户环境查发送记录，像是调度故障",
    knowledge: [
      kn("K1", "faq", "有数", "邮件订阅收不到邮件的排查", false, null),
      kn("K2", "manual", "有数", "订阅与推送", false, null),
    ],
  });

  const upAsk = say(retail, "k2Rn", 9, 40, "你们上次说大屏打开慢新版本优化了，我们想升到 V10.0-Update12");
  m = say(retail, "k2Rn", 9, 41, "最好这周六晚上弄，白天门店在用。先升生产就行");
  suggest(retail, m, "ready", {
    covers: [upAsk.id, m.id],
    content: "好的孙经理，我这边提给运维排期，定了时间马上告诉您。",
    can_answer: true,
    confidence: "high",
    reason: "升级要运维排期，先答应客户、提交升级申请",
  });

  const broker = room("wecom", "g4", "券商客户-BI+BD 支持群", true, 340);
  m = say(broker, "q8Fs", 8, 40, "测试环境的许可证快到期了，能帮忙续一下吗？");
  suggest(broker, m, "edited", {
    handled_by: "李四",
    content: "您好，许可证续期需要商务确认，我们这边先帮您申请。",
    final_content: "您好，测试环境许可证可以在「系统设置 → 许可证」里上传新的许可证文件，我们把文件发您邮箱，替换后重启服务即可生效。",
    adoption: "major",
    missed: "rewritten",
    missed_by: "李四",
    missed_at: at(8, 41),
  });
  demoCandidate(broker, m);
  // 客户转发来一段聊天记录（企业微信 chatrecord）：展开显示里面的文字和截图（泡泡 #48）
  const t0 = new Date(at(8, 30)).getTime();
  say(broker, "q8Fs", 8, 44, "[聊天记录] 陈伟的聊天记录\n总表数大概19万，元数据采集跑了一晚上还没完\n[图片]\n[图片]\n采集任务的配置截图在上面\n[图片]", {
    record: {
      title: "陈伟的聊天记录",
      items: [
        { kind: "text", at: t0, text: "总表数大概19万，元数据采集跑了一晚上还没完" },
        { kind: "image", at: t0 + 60_000, name: "", size: 182000, attachment: { id: "demo-img", filename: "截图.png", mime: "image/png", size: 182000 } },
        { kind: "image", at: t0 + 62_000, name: "", size: 96000, attachment: { id: "demo-img2", filename: "手机看板截图.png", mime: "image/png", size: 96000 } },
        { kind: "text", at: t0 + 120_000, text: "采集任务的配置截图在上面" },
        { kind: "image", at: t0 + 125_000, name: "", size: 88000, error: "下载失败：媒体已过期" },
      ],
    },
    media_error: "聊天记录里有 1 个图片或文件没下载下来",
  });
  // 同事用个人微信在群里说话：按我方处理，不生成建议
  say(broker, "jJ0x", 8, 46, "许可证文件我已经发到您邮箱了，替换时有问题直接打给我就行", { from_customer: false });
  m = say(broker, "q8Fs", 8, 52, "好的，收到，谢谢");
  suggest(broker, m, "dismissed", { auto_dismissed: true, needs_reply: false, reason: "客户在致谢，不需要回复", content: "不客气～" });
  // 客户发了又撤回的一条（会话存档里有撤回记录）
  m = say(broker, "q8Fs", 9, 3, "这个是不是要重启整个集群？", { recalled_at: at(9, 4) });
  suggest(broker, m, "dismissed", { auto_dismissed: true, reason: "客户在群里撤回了这条消息，不用回复，也不再生成 AI 建议", content: null });
  // 刚发出、还能撤回的一条回复
  const ask = say(broker, "q8Fs", 0, 0, "测试环境替换许可证后，要重启哪些服务？");
  ask.sent_at = ask.received_at = new Date(Date.now() - 70_000).toISOString();
  const reply = "替换许可证后，重启 web 服务和调度服务即可生效，数据不会受影响。";
  suggest(broker, ask, "adopted", {
    handled_by: ME.name, handled_at: new Date(Date.now() - 25_000).toISOString(), content: reply, final_content: reply,
    adoption: "exact", delivery: "agent", send_status: "sent", can_answer: true, confidence: "high",
  });
  const fresh: SendTask = {
    id: "t-demo-recall",
    suggestion_id: `s-${ask.id}`,
    content: `@券商_陈伟 ${reply}`,
    mentions: [{ user_id: "wmDEMOq8Fs0000000000000000000000", name: "券商_陈伟", kind: "wechat" }],
    attachments: [],
    status: "sent",
    error: null,
    warning: null,
    agent_id: "客服电脑2",
    agent_label: "中台技术支持",
    created_by: ME.name,
    created_at: new Date(Date.now() - 20_000).toISOString(),
    finished_at: new Date(Date.now() - 17_000).toISOString(),
    recall_until: new Date(Date.now() - 17_000 + RECALL_MS).toISOString(),
  };
  broker.outbox.push({
    id: "t-demo-failed",
    suggestion_id: null,
    content: "新的许可证文件已经发到您邮箱，替换后重启服务即可生效。",
    attachments: [],
    status: "failed",
    error: "中台技术支持没发出（发送电脑的屏幕已锁定），同组没有别的号能发，可以改用 中台运维重新发送",
    agent_id: "客服电脑2",
    agent_label: "中台技术支持",
    created_by: "王五",
    created_at: at(8, 55),
    finished_at: at(8, 56),
  });
  broker.outbox.push(fresh);
  landInChat(broker, fresh);

  const team = room("wecom", "g5", "售后内部协作群", false, 41);
  say(team, null, 8, 20, "今天值班：李四、王五");

  // 企业微信查不到群名的外部客户群（没有客户联系查询权限），需要技术支持手动填写群名
  const unnamed = room("wecom", "wrOgQ1cDEMO7Fk3a", null, true, 3);
  m = say(unnamed, "u7Lp", 9, 48, "你好，看板分享出去的链接别人打不开，提示没有权限");
  suggest(unnamed, m, "ready", {
    content: "您好，分享链接需要对方有项目的查看权限。请在「项目设置 → 成员」里把对方加为查看者，或者改用公开链接分享。",
    can_answer: true,
    confidence: "high",
    reason: "常见权限问题",
  });

  // 负责人、处理人：宋奔离开了，零售群分给了同组的姜瑜；未命名的群还没有负责人，等分配
  const who = (r: Room, owner: string | null, assignee: string | null, open: boolean) =>
    Object.assign(r.group, { owner: owner ? brief(owner) : null, handlers: assignee ? [hand(assignee, at(8, 0))] : [], conversation_open: open });
  who(bank, "姜瑜", "姜瑜", true);
  bank.pair = true; // BI 的群：分技术支持和运维
  bank.teams = ["team-bi", "team-bi-ops"];
  who(factory, "唐已杰", "唐已杰", true);
  who(retail, "宋奔", "姜瑜", true);
  who(broker, "姜瑜", null, false);
  broker.group.line_owners = { bi: brief("姜瑜"), ed: brief("唐已杰") };
  who(unnamed, null, null, true);

  // 发起会话时能挑的群：几个已经结束的，一个唐已杰正在处理的
  const earlier = (days: number, h: number, m: number) => {
    const d = new Date();
    d.setDate(d.getDate() - days);
    d.setHours(h, m, sec(h, m), 0);
    return d.toISOString();
  };
  const past = (r: Room, customer: string | null, days: number, h: number, mi: number, content: string) => {
    const msg = say(r, customer, h, mi, content);
    msg.sent_at = msg.received_at = earlier(days, h, mi);
    return msg;
  };
  const ended = (r: Room, by: string, days: number, h: number, mi: number) =>
    r.ends.push({ id: `end-${r.group.group_id}`, ended_by: by, ended_at: earlier(days, h, mi), closed_count: 0 });
  const logistics = room("wecom", "g6", "物流客户-有数项目群", true, 86);
  past(logistics, "t7Wd", 1, 15, 2, "大屏轮播的时候图表会闪一下，能关掉动画吗？");
  past(logistics, null, 1, 15, 10, "可以的，在大屏设置 → 轮播里把「切换动画」关掉就行，保存后刷新生效。");
  past(logistics, "t7Wd", 1, 15, 31, "好了，谢谢！");
  ended(logistics, "姜瑜", 1, 17, 20);
  const insurance = room("dingtalk", "g7", "保险客户-知数交付群", true, 54);
  past(insurance, "k2Rn", 2, 10, 5, "智能问数能不能限制只查自己部门的数据？");
  past(insurance, null, 2, 10, 22, "可以的，在数据集上配置行权限（按部门字段），智能问数查询时会自动带上当前用户的行权限。");
  ended(insurance, "宋奔", 2, 11, 40);
  const energy = room("wecom", "g8", "能源客户-BD 数据中台群", true, 120);
  say(energy, "h5Bz", 9, 30, "离线任务今天凌晨跑失败了，帮忙看下日志");
  const pharma = room("wecom", "g9", "医药客户-有数项目群", true, 33);
  past(pharma, "x9Kq", 3, 14, 0, "6.2 升级完了，目前没发现问题");
  past(pharma, null, 3, 14, 6, "好的，有问题随时群里说～");
  ended(pharma, "姜瑜", 3, 14, 30);
  who(logistics, "姜瑜", null, false);
  who(insurance, "宋奔", null, false);
  who(energy, "唐已杰", "唐已杰", true);
  who(pharma, "姜瑜", null, false);
  // 企业微信单聊：客户私聊中台运维的发送号，按他所在的客户群认出是示例证券
  const dm = room("wecom", "single:zt-ops:wmDEMOp3Lm0000000000000000000000", "sln", true, 2);
  dm.group.single = { account_id: "zt-ops", account_name: "中台运维", contact_name: "sln", corp_name: null, contact_type: "wechat" };
  const dmAsk = say(dm, "p3Lm", 9, 52, "在吗，我们测试环境的离线任务一直排队不执行，能帮忙看下吗？");
  suggest(dm, dmAsk, "ready", {
    content: "您好，我们来看一下。麻烦发一下排队的任务名和所在项目，以及队列资源页面的截图，方便确认是不是资源组的并发占满了。",
    can_answer: true,
    confidence: "medium",
  });
  who(dm, "姜瑜", "姜瑜", true);

  // BI 的群分技术支持和运维（共用 BI 的发送号）：这一轮两边都要，姜瑜回了技术支持的部分，胡耀民那边还没回；
  // 后面客户又问升级，AI 判断归运维
  const store = room("wecom", "g10", "百货客户-有数项目群", true, 76);
  store.pair = true;
  const both = say(store, "h5Bz", 9, 12, "今天报表导出一直在排队，是不是后台哪里卡住了？另外导出的 Excel 能不能把筛选条件也带上？");
  suggest(store, both, "adopted", {
    content: "您好，导出时在「导出设置」里勾选「附带筛选条件」，导出的 Excel 第一页会列出当时的筛选条件。排队的问题我们运维同事在查导出服务，稍后同步您。",
    final_content: "您好，导出时在「导出设置」里勾选「附带筛选条件」，导出的 Excel 第一页会列出当时的筛选条件。排队的问题我们运维同事在查导出服务，稍后同步您。",
    can_answer: true,
    confidence: "high",
    handled_by: "姜瑜",
    handled_at: at(9, 15),
    duty: "both",
    duty_reason: "导出一直排队要查导出服务和服务器资源（运维）；导出带筛选条件是功能用法（技术支持）",
    sides_done: [{ side: "support", by: "姜瑜", at: at(9, 15), how: "reply" }],
    question: "报表导出一直排队；导出的 Excel 能否带上筛选条件",
  });
  const ourReply = say(store, null, 9, 15, "您好，导出时在「导出设置」里勾选「附带筛选条件」，导出的 Excel 第一页会列出当时的筛选条件。排队的问题我们运维同事在查导出服务，稍后同步您。");
  ourReply.sender_name = "数帆小易";
  const upgrade = say(store, "h5Bz", 9, 40, "另外我们下周想把有数升级到 6.3，需要提前准备什么？");
  suggest(store, upgrade, "ready", {
    content: "您好，升级前请准备：1）确认服务器磁盘剩余 30% 以上；2）提前备份元数据库；3）约一个业务低峰的时间窗口（约 1 小时）。我们会提前一天和您确认升级步骤。",
    can_answer: true,
    confidence: "medium",
    duty: "ops",
    duty_reason: "版本升级要运维准备环境和升级窗口",
    question: "下周升级有数到 6.3 需要提前准备什么",
  });
  who(store, "姜瑜", "姜瑜", true);
  store.group.handlers.push(hand("胡耀民", at(9, 12)));
  store.teams = ["team-bi", "team-bi-ops"];
  store.joins = [{
    id: "join1", staff_name: "胡耀民", by_name: null, kind: "ai_add", side: "ops", from_name: null,
    reason: "导出一直排队要查导出服务和服务器资源", at: at(9, 12),
  }];

  // 运维的问题：会话刚开就由 AI 从技术支持转给胡耀民
  const chain = room("wecom", "g11", "连锁客户-有数项目群", true, 58);
  chain.pair = true;
  const down = say(chain, "x9Kq", 10, 5, "有数页面打不开了，一直转圈，服务器是不是挂了？");
  suggest(chain, down, "ready", {
    content: "您好，我们马上排查服务状态，麻烦告知大概从几点开始打不开、是所有人都打不开还是部分人？",
    can_answer: true,
    confidence: "medium",
    duty: "ops",
    duty_reason: "整个系统访问不了，像服务挂了，要运维上服务器查",
    question: "有数页面整体打不开，怀疑服务器挂了",
  });
  who(chain, "宋奔", "胡耀民", true);
  chain.teams = ["team-bi", "team-bi-ops"];
  chain.joins = [{
    id: "join2", staff_name: "胡耀民", by_name: null, kind: "ai_switch", side: "ops", from_name: "宋奔",
    reason: "整个系统访问不了，像服务挂了", at: at(10, 5),
  }];

  // 三个组的号都在的群（数帆小易、平台-小帆、平台-小数）：每组各一人，各自用本组的号回复，各自结束各自那边
  const securities = room("wecom", "g12", "证券客户-网易-BD&BI-支持", true, 140);
  // 按号分左右（泡泡 #44）：?as=tangyijie（中台技术支持）看小帆的都在右边，不管是唐已杰还是陆宣任发的；
  // 小易、小数是别的组的号，放左边标「我方·组名」。?as=jiangyu 看小易在右边，?as=guowenbin 看小数在右边
  const via = (sender_id: string, sender_name: string, sent_by: string): Partial<Message> => ({ sender_id, sender_name, sent_by });
  say(securities, "m4Qe", 9, 30, "昨天说的数据集权限，现在能看了吗？报表里那张中台的表也要能看");
  say(securities, null, 9, 32, "有数这边已经给您开通数据集权限，刷新页面就能看到。", via("xiaoyi", "数帆小易", "姜瑜"));
  say(securities, null, 9, 33, "数据中台这边对应的表授权也加上了。", via("xiaofan", "平台-小帆", "唐已杰"));
  say(securities, null, 9, 34, "运维这边顺带把同步任务的超时调大了，夜里不会再卡住。", via("xiaoshu", "平台-小数", "郭文彬"));
  say(securities, null, 9, 35, "补充一下：表授权已经同步到报表那边了，有问题随时在群里说。", via("xiaofan", "平台-小帆", "陆宣任"));
  say(securities, "m4Qe", 9, 36, "好的，都能看到了，谢谢");
  const ask3 = say(securities, "m4Qe", 10, 20, "有数报表里接的数据中台那张表今天没更新，是同步任务没跑还是报表缓存的问题？");
  suggest(securities, ask3, "ready", {
    content: "您好，我们分两头看：数据中台这边查一下今天的同步任务有没有跑成功，有数这边看报表缓存是不是还停在昨天。麻烦告知是哪张表、哪个报表。",
    can_answer: true,
    confidence: "medium",
    question: "有数报表接的数据中台表今天没更新",
  });
  Object.assign(securities.group, {
    owner: brief("唐已杰"),
    handlers: [hand("唐已杰", at(10, 20)), hand("郭文彬", at(10, 20)), hand("姜瑜", at(10, 21))],
    conversation_open: true,
  });
  securities.teams = ["team-bi", "team-zt", "team-ops", "team-bi-ops"];
  securities.pair = true;

  // 泡泡 #77：整个群的负责人是中台运维的郭文彬，中台组那一份按任务表绑给唐已杰；唐已杰不在线转给了陆宣任，
  // 陆宣任看到的是「替唐已杰」，不是「替郭文彬」
  const bus = room("wecom", "g13", "公交客户-网易-BD-支持", true, 66);
  // 泡泡 #81：客户发了两张图，再分别引用着问；企业微信只给「CJQ：[图片]」，不说是哪一张
  say(bus, "b7Tn", 11, 50, "[图片]", {
    msg_type: "image",
    attachment: { id: "demo-img", filename: "延迟监控.png", mime: "image/png", size: 182000 },
  });
  // 泡泡 #94：聊天里的网址能点开
  say(bus, "b7Tn", 11, 52, "这个是任务列表那边看的 https://bdms.example.com/task/list?id=1024，你们能打开吗");
  say(bus, "b7Tn", 11, 56, "「CJQ：[图片]」\n- - - - - - - - - - - - - - -\n这张是中午截的，延迟已经到 20 分钟了");
  say(bus, "b7Tn", 11, 57, "[图片]", {
    msg_type: "image",
    attachment: { id: "demo-img2", filename: "消费积压.png", mime: "image/png", size: 96_000 },
  });
  const busAsk = say(bus, "b7Tn", 11, 58, "「CJQ：[图片]」\n- - - - - - - - - - - - - - -\n实时任务从中午开始延迟越来越大，帮忙看下");
  suggest(bus, busAsk, "ready", {
    content: "您好，我们先看下这个实时任务的消费积压和资源占用，麻烦发一下任务名。",
    can_answer: true,
    confidence: "medium",
  });
  Object.assign(bus.group, { owner: brief("郭文彬"), handlers: [hand("陆宣任", at(12, 4))], conversation_open: true });
  bus.teams = ["team-zt", "team-ops"];
  bus.teamOwners = { "team-zt": "唐已杰" };
  bus.joins = [{
    id: "join-bus", staff_name: "陆宣任", by_name: null, kind: "away_switch", side: "team", team_name: "中台组",
    from_name: "唐已杰", at: at(12, 4),
  }];

  // 泡泡：研发同事在内部群里问；另一位同事私聊「有数支持」
  const popoGroup = room("popo", "6791520", "有数研发-客户问题对接群", false, 17);
  m = say(popoGroup, "zhangwei03", 10, 12, "客户说 V10 的行列权限配了不生效，有没有排查步骤？");
  suggest(popoGroup, m, "ready", {
    content: "行列权限不生效先看三处：1）数据集是不是开了「启用行列权限」；2）用户所在角色有没有绑到这条规则；3）用的是不是直连数据集（直连要在数据源上另配）。截图里看着是第 2 条，角色没绑。",
    can_answer: true,
    confidence: "medium",
    reason: "知识库有行列权限排查清单，截图显示规则没绑角色",
    knowledge: [kn("K1", "manual", "有数", "行列权限配置与排查", true, null)],
  });
  who(popoGroup, "姜瑜", "姜瑜", true);
  // 泡泡图文混排：一条消息里文字、表情和两张截图（第 2 张后端单存成「#img1」），页面上收回一个气泡
  const mixed = say(popoGroup, "zhangwei03", 10, 15, "[图片]现在经常遇到这样的发问[emts]_popo_emoticon_sys_00129_ \n捂脸 \n[捂脸][/emts]\n看板打开要等十几秒：\n[图片]", {
    attachment: { id: "demo-img", filename: "截图.png", mime: "image/png", size: 182000, extract_status: "done", extracted_text: "导出 Excel 超时" },
  });
  say(popoGroup, "zhangwei03", 10, 15, "[图片]", {
    msg_type: "image", external_id: `${mixed.external_id}#img1`,
    attachment: { id: "demo-img2", filename: "手机看板截图.png", mime: "image/png", size: 96000 },
  });
  say(popoGroup, "zhangwei03", 10, 16, "好的，我先等等看[呲牙]");
  const popoDm = room("popo", "p2p:lina06@corp.netease.com", "李娜", false, 4);
  popoDm.group.single = { account_id: "popo-bot", account_name: POPO_ACCOUNT, contact_name: "李娜", corp_name: null, contact_type: "popo" };
  m = say(popoDm, "lina06", 10, 20, "中台离线任务的依赖能不能跨项目配？我们这边有个需求");
  suggest(popoDm, m, "ready", {
    content: "可以，跨项目依赖在任务的「调度配置 → 上游依赖」里选「跨项目」，再搜对方项目的任务。前提是两个项目在同一个集群，并且你对上游项目有只读权限。",
    can_answer: true,
    confidence: "high",
    reason: "数据中台手册写了跨项目依赖的配置方法",
    knowledge: [kn("K1", "manual", "数据中台", "离线任务跨项目依赖", true, null)],
  });
  who(popoDm, "唐已杰", "唐已杰", true);

  // 先回了「收到，我看下」、还在等正式答复：建议卡照样显示 AI 建议，正式答复发出后挂回这一轮
  const fund = room("wecom", "g-ack", "基金客户-有数技术支持群", true, 40);
  m = say(fund, "q8Fs", 10, 30, "仪表板上的筛选器能不能默认选上个月？每次打开都要手动选");
  suggest(fund, m, "edited", {
    handled_by: ME.name, handled_at: at(10, 30), final_content: "收到，我看下",
    reply_kind: "ack", ack_content: "收到，我看下", acked_at: at(10, 30), acked_by: ME.name, awaiting_answer: true,
    created_at: at(10, 30),
    content: "可以的。在筛选器的「默认值」里选「动态时间 → 上月」，保存后每次打开都会默认选上个月，不用手动选。",
    short_reply: "可以，筛选器默认值选「动态时间 → 上月」就行",
    can_answer: true, confidence: "high", reason: "产品手册里写了筛选器可以设动态默认值",
    knowledge: [kn("K1", "manual", "有数", "筛选器：设置默认值", true, "https://study.sf.163.com/documents/read/manual/filter-default.md")],
  });
  say(fund, null, 10, 30, "@券商_陈伟 收到，我看下");
  who(fund, ME.name, ME.name, true);
  return [bank, factory, retail, broker, team, unnamed, logistics, insurance, energy, pharma, dm, store, chain, securities, bus, fund, popoGroup, popoDm];
}

/** 这一份原本该谁（和后台一样）：单独绑的组负责人；没有就看群负责人、产品线负责人，是这个组的人才算 */
function slotOwner(r: Room, h: Handler): StaffBrief | null {
  if (h.assist) return null;
  if (!h.team_id) return r.group.owner ?? null;
  const named = r.teamOwners?.[h.team_id];
  if (named) return brief(named);
  const teamOf = (o: StaffBrief | null | undefined) => STAFF.find((x) => x.id === o?.id)?.team?.id;
  return [r.group.owner, ...Object.values(r.group.line_owners ?? {})].find((o) => o && teamOf(o) === h.team_id) ?? null;
}

/** 页面上看到的处理人：不分技术支持和运维的群不标哪一边；自己那一行带这一份的负责人 */
const handlersOf = (r: Room): Handler[] =>
  r.group.conversation_open
    ? r.group.handlers.map((h) => ({ ...h, side: r.pair ? h.side : null, ...(h.id === ME.id ? { slot_owner: slotOwner(r, h) } : {}) }))
    : [];
const mineIn = (r: Room) => r.group.conversation_open && r.group.handlers.some((h) => h.id === ME.id);

const rooms = build();

/** 我方回了话（工作台发出，或同事直接在群里说）：before 之前客户发的、还没回的都算已回复 */
function answerBefore(r: Room, before: string, who: string | null) {
  for (const it of r.items) {
    const s = it.suggestion;
    if (s && PENDING.includes(s.status) && it.message.sent_at < before)
      Object.assign(s, { status: "answered", handled_by: who, handled_at: new Date().toISOString() });
  }
}

/** 技术支持只看自己负责的群、正在处理的群；管理员看全部 */
function visibleTo(r: Room): boolean {
  if (ME.role === "admin") return true;
  const g = r.group;
  return g.owner?.id === ME.id || Object.values(g.line_owners ?? {}).some((o) => o?.id === ME.id)
    || Object.values(r.teamOwners ?? {}).includes(ME.name)
    || mineIn(r)
    // BI 运维看得到所有 BI 的群（群负责人是 BI 组的）
    || (ME.team?.id === "team-bi-ops" && sideOfStaff(g.owner?.id) === "support");
}

/** 主动发起会话：开一个归自己的会话（等着分配的就接过来） */
function startIn(r: Room): ConversationStart {
  const s: ConversationStart = { id: `start${++seq}`, started_by: ME.name, started_at: new Date().toISOString() };
  if (!r.group.conversation_open) {
    r.group.conversation_open = true;
    r.group.started_by = ME.name;
    (r.starts ??= []).push(s);
  }
  if (!r.group.handlers.some((h) => h.id === ME.id)) r.group.handlers.push(hand(ME.name));
  return s;
}
const PENDING: Suggestion["status"][] = ["generating", "ready", "failed"];
const OPEN: Suggestion["status"][] = PENDING;

// 和后台一样：客户消息之后我方在群里说过话的，一并算已回复
for (const r of rooms) {
  r.items.forEach((it, i) => {
    const s = it.suggestion;
    if (!s || !PENDING.includes(s.status)) return;
    const reply = r.items.slice(i + 1).find((x) => !x.message.from_customer && x.message.sent_at > it.message.sent_at);
    if (reply) Object.assign(s, { status: "answered", handled_by: reply.message.sender_name, handled_at: reply.message.sent_at });
  });
}

const MIXED_BI = /BI|有数|知数/i;
const MIXED_ED = /BD|中台/i;
function summary(r: Room): Group {
  const last = r.items[r.items.length - 1]?.message;
  const name = r.group.group_name ?? "";
  return {
    ...r.group,
    handlers: handlersOf(r),
    mixed: MIXED_BI.test(name) && MIXED_ED.test(name),
    line_owners: r.group.line_owners ?? {},
    last_message_at: last?.sent_at ?? r.group.last_message_at,
    last_content: last?.content ?? r.group.last_content ?? "",
    // 客户发来、我方还没回的消息条数：并进同一轮建议的，那一轮没处理就都算
    pending_count: r.items.filter((i) => {
      const s = i.suggestion;
      if (!s) return false;
      // 分技术支持和运维的群：只归对方的那一轮不算我的；两边都要、对方回过了、我这边还没回的算我的
      const mine = r.pair && r.group.conversation_open ? (r.group.handlers.find((h) => h.id === ME.id)?.side ?? null) : null;
      if (mine && (s.duty === "support" || s.duty === "ops") && s.duty !== mine && PENDING.includes(s.status)) return false;
      if (mine && s.duty === "both" && !PENDING.includes(s.status) && s.status !== "merged" && s.status !== "closed")
        return !(s.sides_done ?? []).some((d) => d.side === mine);
      if (s.status === "merged") return PENDING.includes(r.items.find((x) => x.suggestion?.id === s.merged_into)?.suggestion?.status ?? "merged");
      return PENDING.includes(s.status);
    }).length,
    ended_at: r.group.conversation_open ? null : (r.ends[r.ends.length - 1]?.ended_at ?? null),
    ended_by: r.group.conversation_open ? null : (r.ends[r.ends.length - 1]?.ended_by ?? null),
  };
}

function findSuggestion(id: string): Suggestion | undefined {
  for (const r of rooms) for (const i of r.items) if (i.suggestion?.id === id) return i.suggestion;
}

function findTask(id: string): { room: Room; task: SendTask } | undefined {
  for (const r of rooms) {
    const task = r.outbox.find((t) => t.id === id);
    if (task) return { room: r, task };
  }
}

/** 演示群里能 @ 的人：在群里说过话、有名字的客户，加上几位员工；「张伟」有两个，演示同名的提示。 */
function membersOf(r: Room): Member[] {
  const seen = new Map<string, Member>();
  for (const { message: m } of [...r.items].reverse()) {
    if (!m.sender_name || seen.has(m.sender_id)) continue;
    seen.set(m.sender_id, {
      id: m.sender_id, name: m.sender_name, kind: m.sender_kind, customer: m.from_customer, last_spoke_at: m.sent_at, duplicate: false,
    });
  }
  const extra: Member[] = [
    { id: "wmDEMOzw1", name: "张伟", kind: "wechat", customer: true, last_spoke_at: "2026-12-16T09:33:00Z", duplicate: true,
      said: 39, note: "备注 华东证券张伟 · 微信名 云上清风" },
    { id: "woDEMOzw2", name: "张伟", kind: "wecom", customer: true, last_spoke_at: "2026-12-16T09:35:00Z", duplicate: true,
      said: 2, note: "某某金汇信托" },
    { id: "wmDEMOlj", name: "刘静", kind: "wechat", customer: true, last_spoke_at: null, duplicate: false },
    { id: "jiangyu", name: "姜瑜", kind: "internal", customer: false, last_spoke_at: null, duplicate: false },
    // 我方别的组用的号（泡泡 #75）：姜瑜是 BI 组，平台-小帆是中台技术支持的号
    { id: "pingtai-xiaofan", name: "平台-小帆", kind: "internal", customer: false, last_spoke_at: null, duplicate: false, account_team: "中台组" },
  ];
  return [...seen.values(), ...extra.filter((x) => !seen.has(x.id))];
}

/** 模拟发送电脑：排队 → 发送中 → 已发出 → 几秒后会话存档回来一份，出现在聊天记录里（撤回放到那条下面）。 */
function deliver(r: Room, task: SendTask, warning: string | null = null) {
  const step = (ms: number, fn: () => void) => setTimeout(() => r.outbox.includes(task) && task.status !== "cancelled" && fn(), ms);
  step(1500, () => (task.status = "sending"));
  step(3500, () => {
    task.status = "sent";
    answerBefore(r, task.created_at, task.created_by);
    task.finished_at = new Date().toISOString();
    task.recall_until = new Date(Date.now() + RECALL_MS).toISOString();
    task.warning = warning;
    if (task.quote) task.quote_mode = "native";
  });
  step(7000, () => task.status === "sent" && landInChat(r, task));
}

// 我方回客户用的企业微信号 → 用它的组（数帆小易 BI 组、平台-小帆 中台组、平台-小数 中台运维）
const ACCOUNT_TEAM: Record<string, string> = Object.fromEntries([
  ["xiaoyi", "team-bi"], ["xiaofan", "team-zt"], ["xiaoshu", "team-ops"], ...AGENTS.map((a) => [a.account_id, a.team_id]),
]);
/** 看的人自己组用的号：自己组有号用自己组的，BI 运维和 BI 共用小易；没分组的我方号都算自己的 */
const MY_SIDE = ME.team ? ([ME.team.id, ME.team.ops_for_team_id].find((t) => t && Object.values(ACCOUNT_TEAM).includes(t)) ?? null) : null;
const ownTeam = (team?: string | null) => !MY_SIDE || !team || team === MY_SIDE;
/** 会话页：自己组的号发的放右边（泡泡 #44），别的组的号标「我方·组名」 */
function withSide(item: InboxItem): InboxItem {
  const m = item.message;
  const team = ACCOUNT_TEAM[m.sender_id];
  if (m.from_customer || !team) return item;
  return { ...item, message: { ...m, our_account: true, own_account: ownTeam(team), account_team: TEAMS.find((t) => t.id === team)?.name ?? null } };
}

/** 发出的消息从会话存档回来：说话人是发送电脑登录的号 */
function landInChat(r: Room, task: SendTask) {
  const now = new Date().toISOString();
  const who: Partial<Message> = { sender_name: "数帆小易", sender_id: "xiaoyi", recalled_at: task.recall_status === "recalled" ? now : null };
  const ids: string[] = [];
  for (const a of task.attachments) {
    const image = a.mime.startsWith("image/");
    const m = say(r, null, 0, 0, image ? "[图片]" : "[文件]", { ...who, attachment: a, msg_type: image ? "image" : "file" });
    m.sent_at = m.received_at = task.finished_at ?? now;
    ids.push(m.id);
  }
  if (task.content) {
    // 企业微信的真引用在会话存档里是「回复: 原话」加分隔线拼在回复前面；钉钉、飞书只有回复的字
    const text =
      task.quote && r.group.channel === "wecom"
        ? `回复: ${task.quote.summary}\n${"- ".repeat(18).trim()}\n${task.content}`
        : task.content;
    const m = say(r, null, 0, 0, text, who);
    m.sent_at = m.received_at = task.finished_at ?? now;
    ids.push(m.id);
  }
  task.message_ids = ids;
  task.landed = true;
  for (const i of r.items) if (ids.includes(i.message.id)) i.message.sent_by = task.created_by;
}

/** 模拟发送电脑撤回：等发送电脑 → 撤回中 → 已撤回，回复的那条客户消息回到待回复。 */
function recallIt(task: SendTask) {
  task.recall_status = "queued";
  task.recall_by = ME.name;
  task.recall_error = null;
  setTimeout(() => task.recall_status === "queued" && (task.recall_status = "recalling"), 1200);
  setTimeout(() => {
    if (task.recall_status !== "recalling") return;
    task.recall_status = "recalled";
    // 会话存档里随后也有撤回记录：聊天记录里那几条标上已撤回
    for (const r of rooms) for (const i of r.items) if (task.message_ids?.includes(i.message.id)) i.message.recalled_at = new Date().toISOString();
    const s = task.suggestion_id ? findSuggestion(task.suggestion_id) : undefined;
    if (s && (s.status === "adopted" || s.status === "edited")) {
      Object.assign(s, { status: "ready", handled_by: null, handled_at: null, adoption: null, send_status: null, sent_at: null, delivery: null });
    }
  }, 4200);
}

const handled = (s: Suggestion, status: Suggestion["status"]) => {
  s.status = status;
  s.handled_by = ME.name;
  s.handled_at = new Date().toISOString();
  return s;
};

/** 演示版的选号：按处理同事（演示里是管理员李四，没分组，就按群负责人）所在的组，组里的号都不在线就问要不要改用别组的号 */
function routeOf(groupId: string): SendRoute {
  const r = rooms.find((x) => x.group.group_id === groupId);
  const ownerTeam = STAFF.find((x) => x.id === r?.group.owner?.id)?.team ?? null;
  const team = ME.team ?? ownerTeam;
  const members = AGENTS.filter((a) => (IN_GROUP[groupId] ?? []).includes(a.agent_id));
  const mine = members.filter((a) => a.team_id === team?.id);
  const pickFrom = (list: SendAgent[]) =>
    list.find((a) => PRIMARY.get(`${groupId}:${a.team_id}`) === a.agent_id) ?? list[0];
  const accounts = AGENTS.map((a) => ({
    agent_id: a.agent_id, label: a.label!, team_id: a.team_id ?? null, team_name: a.team_name ?? null,
    member: members.includes(a), ready: !!a.ready,
    primary: pickFrom(members.filter((m) => m.team_id === a.team_id)) === a,
  }));
  const base = { team_id: team?.id ?? null, team_name: team?.name ?? null, accounts };
  const ready = (mine.length ? mine : members).filter((a) => a.ready);
  if (ready.length) {
    const a = pickFrom(ready);
    return { ...base, agent: { agent_id: a.agent_id, label: a.label!, ready: true }, confirm: null, message: null };
  }
  const other = mine.length ? pickFrom(members.filter((a) => a.ready && !mine.includes(a)).reverse()) : undefined;
  const names = (mine.length ? mine : members).map((a) => `「${a.label}」`).join("、");
  return {
    ...base,
    agent: null,
    confirm: other ? { agent_id: other.agent_id, label: other.label! } : null,
    message: mine.length ? `${team?.name}发消息用的企业微信${names}现在没连上` : names ? `这个群里发消息用的企业微信${names}都没连上` : "没有能发这个群的企业微信",
  };
}

function routeFor(groupId: string, agentId: unknown) {
  const route = routeOf(groupId);
  if (typeof agentId === "string" && agentId) {
    const a = AGENTS.find((x) => x.agent_id === agentId)!;
    return { agent_id: a.agent_id, label: a.label! };
  }
  if (route.agent) return route.agent;
  if (route.confirm)
    throw new MockHttpError(409, {
      code: "confirm_agent",
      message: `${route.message}。要改用 ${route.confirm.label} 发吗？`,
      agent_id: route.confirm.agent_id,
      label: route.confirm.label,
    });
  throw new MockHttpError(409, `${route.message}，消息没发出去。${SEND_HELP}`);
}

const CLI_TOKENS = [{ id: "cli-0", name: "公司笔记本", hint: "x7Qd", created_at: new Date().toISOString(), expires_at: new Date(Date.now() + 80 * 86400_000).toISOString(), last_used_at: new Date(Date.now() - 12 * 60_000).toISOString() as string | null, expired: false }];

async function handle(path: string, query: URLSearchParams, method: string, body: unknown): Promise<unknown> {
  const data = (body && typeof body === "object" && !(body instanceof FormData) ? body : {}) as Record<string, unknown>;
  // 和后台一样：开发只能用运营看板，别的接口 403
  if (ME.role === "developer" && !path.startsWith("ops/") && !["auth/state", "auth/me", "auth/logout"].includes(path))
    throw new MockHttpError(403, "开发只能看运营看板");
  if (path.startsWith("portal/")) return handlePortal(path.slice(7), query, method, data, { name: ME.name, email: ME.email ?? `${ME.username}@example.com`, username: ME.username, role: ME.role }, body);

  if (path === "cli/tokens" && method === "POST") {
    const t = { id: `cli-${CLI_TOKENS.length + 1}`, name: String(data.name), hint: "Demo", created_at: new Date().toISOString(), expires_at: new Date(Date.now() + 90 * 86400_000).toISOString(), last_used_at: null, expired: false };
    CLI_TOKENS.unshift(t);
    return { ...t, token: "wbcli_演示令牌不能用Demo" };
  }
  if (path === "cli/tokens") return [...CLI_TOKENS];
  if (path.startsWith("cli/tokens/")) return void CLI_TOKENS.splice(CLI_TOKENS.findIndex((t) => path.endsWith(t.id)), 1);
  if (path === "cli/queries") return [["青岚科技", "found", 12], ["青岚", "candidates", 13]].map(([query, outcome, min]) => ({ staff_name: ME.name, token_name: "公司笔记本", query, outcome, at: new Date(Date.now() - Number(min) * 60_000).toISOString() }));
  if (path === "auth/state") return { needs_setup: false, sso_enabled: true, sso_login_url: "/api/auth/sso/login", sso_logout_url: null, password_login: false };
  if (path === "sso/accounts") return SSO_ACCOUNTS;
  const ssoNew = path.match(/^sso\/accounts\/([^/]+)\/staff$/);
  if (ssoNew) {
    const a = SSO_ACCOUNTS.find((x) => x.subject === decodeURIComponent(ssoNew[1]).toLowerCase());
    if (!a) return null;
    const s = member(a.fullname ?? a.subject, a.subject, "support", null, false, { has_password: false, sso_subject: a.subject });
    STAFF.push(s);
    a.staff_id = s.id;
    a.staff_name = s.name;
    return a;
  }
  const ssoHit = path.match(/^sso\/accounts\/([^/]+)$/);
  if (ssoHit) {
    const subject = decodeURIComponent(ssoHit[1]).toLowerCase();
    let a = SSO_ACCOUNTS.find((x) => x.subject === subject);
    const unbind = (x: SsoAccount) => {
      const s = STAFF.find((m) => m.id === x.staff_id);
      if (s) s.sso_subject = null;
      x.staff_id = x.staff_name = null;
    };
    if (method === "DELETE") {
      if (a) SSO_ACCOUNTS.splice(SSO_ACCOUNTS.indexOf(a), 1);
      return null;
    }
    if (!a) {
      a = { subject, fullname: null, email: null, staff_id: null, staff_name: null, suggested_staff_id: null, last_login_at: null };
      SSO_ACCOUNTS.push(a);
    }
    if (a.staff_id) unbind(a);
    const s = STAFF.find((m) => m.id === data.staff_id);
    if (s) {
      const old = SSO_ACCOUNTS.find((x) => x.staff_id === s.id);
      if (old) unbind(old);
      a.staff_id = s.id;
      a.staff_name = s.name;
      s.sso_subject = subject;
    }
    return a;
  }
  if (path === "auth/me" || path === "auth/login" || path === "auth/setup") return ME;
  if (path === "auth/me/status") {
    ME.status = data.status as Staff["status"];
    ME.online = ME.status === "online";
    return ME;
  }
  if (path === "teams" && method === "POST") {
    const t = { id: `team-${++seq}`, name: String(data.name).trim() };
    TEAMS.push(t);
    return t;
  }
  if (path === "teams") return TEAMS;
  const teamHit = path.match(/^teams\/([^/]+)$/);
  if (teamHit) {
    const t = TEAMS.find((x) => x.id === teamHit[1])!;
    if ("lead_id" in data) {
      t.lead_id = (data.lead_id as string | null) ?? null;
      t.lead_name = STAFF.find((x) => x.id === t.lead_id)?.name ?? null;
    }
    if ("ops_for_team_id" in data) {
      t.ops_for_team_id = (data.ops_for_team_id as string | null) ?? null;
      t.ops_for_team_name = TEAMS.find((x) => x.id === t.ops_for_team_id)?.name ?? null;
    }
    if ("popo_owner_id" in data) {
      t.popo_owner_id = (data.popo_owner_id as string | null) ?? null;
      t.popo_owner_name = STAFF.find((x) => x.id === t.popo_owner_id)?.name ?? null;
    }
    return t;
  }
  if (path === "staff" && method === "GET")
    return STAFF.map((s) => ({
      ...s,
      open_count: rooms.filter((r) => r.group.conversation_open && r.group.handlers.some((h) => h.id === s.id)).length,
      on_duty: s.name === "唐已杰",
    }));
  if (path === "staff" && method === "POST") {
    const team = TEAMS.find((t) => t.id === data.team_id) ?? null;
    const s = member(String(data.name), String(data.username), data.role as Staff["role"], team, false, { last_seen: null });
    STAFF.push(s);
    return s;
  }
  const edit = path.match(/^staff\/([^/]+)$/);
  if (edit) {
    const s = STAFF.find((x) => x.id === edit[1])!;
    if (typeof data.name === "string") s.name = data.name;
    if (data.role) s.role = data.role as Staff["role"];
    if (data.clear_team) s.team = null;
    else if (data.team_id) s.team = TEAMS.find((t) => t.id === data.team_id) ?? null;
    if (typeof data.active === "boolean") s.active = data.active;
    if (typeof data.email === "string") s.email = data.email || null;
    return s;
  }

  if (path === "updates") return { version: "demo" };

  // 新消息提醒：演示里切到别的标签页后，每 8 秒「来」一条分给我的客户消息
  if (path === "alerts") {
    const now = Date.now();
    const after = query.get("after");
    const items = [];
    if (after) {
      const DEMO_ALERTS = [
        { channel: "wecom", group_id: "g1", group_name: "银行客户-有数项目群", sender_name: "王经理", preview: "报表导出一直转圈，麻烦帮忙看下" },
        { channel: "feishu", group_id: "g3", group_name: "零售客户-有数运维群", sender_name: "李工", preview: "数据集同步失败了，日志里报超时" },
        { channel: "wecom", group_id: "g1", group_name: "银行客户-有数项目群", sender_name: "王经理", preview: "我们这边比较急，下午要给领导看" },
      ];
      for (let t = Math.ceil(new Date(after).getTime() / 8000) * 8000; t <= now; t += 8000) {
        const a = DEMO_ALERTS[(t / 8000) % DEMO_ALERTS.length];
        items.unshift({ id: `alert-${t}`, kind: "message", at: new Date(t).toISOString(), ...a });
      }
    }
    return { now: new Date(now).toISOString(), items: items.slice(0, 50) };
  }

  if (path === "send/status")
    return {
      enabled: true,
      ready: AGENTS.some((a) => a.ready),
      agents: agentsNow().filter((a) => a.online),
      popo: { enabled: true, ready: true, account_name: POPO_ACCOUNT, detail: null, last_event_at: at(10, 20), p2p_enabled: true, receive_groups: ["6791520"], allow_groups: ["6791520"] },
      feishu: { enabled: true, ready: true, connected: true, bot_name: `${FEISHU_BOT}、平台-小帆`, detail: null, last_event_at: at(9, 35), allow_chats: ["g3"], mode: "mixed", mode_note: `${FEISHU_BOT}实时收消息；平台-小帆和七鱼并行，每十几秒读一次` },
      dingtalk: {
        enabled: true,
        ready: dingtalkLoggedIn,
        logged_in: dingtalkLoggedIn,
        connected: dingtalkLoggedIn,
        account_name: dingtalkLoggedIn ? DINGTALK_ACCOUNT : null,
        corp_name: dingtalkLoggedIn ? "网易数帆售后" : null,
        detail: dingtalkLoggedIn ? null : "还没登录钉钉账号",
        last_event_at: at(9, 38),
        allow_chats: ["g2"],
        receive_chats: null,
        mode: "listen",
      },
    };
  if (path === "feishu/chats") return feishuChats();
  if (path === "popo/chats") return popoChats();
  if (/^popo\/chats\/[^/]+$/.test(path) && method === "PATCH") return popoChats().groups[0];
  if (/^feishu\/chats\/[^/]+\/sync$/.test(path)) return { created: 0 };
  if (path === "dingtalk/chats") return dingtalkChats();
  if (/^dingtalk\/chats\/[^/]+\/sync$/.test(path)) return { created: 2 };
  if (path === "dingtalk/login" && method === "POST")
    return (dingtalkLogin = {
      state: "waiting",
      url: "https://login.dingtalk.com/oauth2/device/verify",
      code: "QWER-7K2D",
      started_at: new Date().toISOString(),
      error: null,
    });
  if (path === "dingtalk/login") {
    // 演示：等 8 秒当作已在手机上点了同意
    if (dingtalkLogin.state === "waiting" && Date.now() - Date.parse(dingtalkLogin.started_at ?? "") > 8000) {
      dingtalkLogin = { ...dingtalkLogin, state: "done" };
      dingtalkLoggedIn = true;
    }
    return dingtalkLogin;
  }
  if (path === "dingtalk/logout") {
    dingtalkLoggedIn = false;
    dingtalkLogin = { state: "idle", url: null, code: null, started_at: null, error: null };
    return { ok: true };
  }
  if (path === "send/agents") return agentsNow();
  // 演示：「刷新二维码」换一张；「打开企业微信」、点画面上的按钮只是收下
  const scanAction = path.match(/^send\/agents\/(.+)\/scan\/(refresh|click|open)$/);
  if (scanAction) {
    const a = AGENTS.find((x) => x.agent_id === decodeURIComponent(scanAction[1]));
    if (a?.scan && scanAction[2] === "refresh")
      a.scan = { ...a.scan, seq: a.scan.seq + 1, captured_at: seen(0), expires_at: new Date(Date.now() + 300_000).toISOString() };
    return { queued: true };
  }
  if (path === "send/accounts") return SEND_ACCOUNTS;
  if (path === "send/route" && method === "GET") return routeOf(query.get("group_id") ?? "");
  if (path === "send/route" && method === "PUT") {
    const k = `${data.group_id}:${data.team_id}`;
    if (data.agent_id) PRIMARY.set(k, String(data.agent_id));
    else PRIMARY.delete(k);
    return undefined;
  }
  const agentEdit = path.match(/^send\/agents\/(.+)$/);
  if (agentEdit) {
    const id = decodeURIComponent(agentEdit[1]);
    const a = AGENTS.find((x) => x.agent_id === id)!;
    if (method === "DELETE") {
      AGENTS.splice(AGENTS.indexOf(a), 1);
      return undefined;
    }
    if ("team_id" in data) {
      const t = TEAMS.find((x) => x.id === data.team_id);
      Object.assign(a, { team_id: t?.id ?? null, team_name: t?.name ?? null });
    }
    if ("account_id" in data) {
      const acc = SEND_ACCOUNTS.find((x) => x.account_id === data.account_id);
      Object.assign(a, acc
        ? { account_id: acc.account_id, account_name: acc.name, account_source: "admin", label: acc.name }
        : { account_source: "learned" });
    }
    if ("holder_id" in data) {
      const who = STAFF.find((x) => x.id === data.holder_id);
      Object.assign(a, { holder_id: who?.id ?? null, holder_name: who?.name ?? null });
    }
    return a;
  }

  if (path === "groups/directory") {
    const q = (query.get("q") ?? "").toLowerCase();
    const kind = query.get("kind") ?? "all";
    const fresh = (r: Room) => !!r.group.single && !r.items.length; // 发起了、第一句还没发的好友
    const chatted = kind === "friend" ? [] : rooms
      .filter((r) => !fresh(r))
      .map(summary)
      .filter((g) => !q || [g.group_name ?? g.group_id, (g.single && linkedCustomer(g.group_id)) || ""]
        .some((v) => v.toLowerCase().includes(q)))
      .sort((a, b) => b.last_message_at.localeCompare(a.last_message_at))
      .map((g): DirectoryGroup => ({
        channel: g.channel, group_id: g.group_id, group_name: g.group_name, is_external_group: g.is_external_group,
        last_message_at: g.last_message_at, owner: g.owner, handlers: g.handlers, conversation_open: g.conversation_open,
        ended_at: g.ended_at, ended_by: g.ended_by, single: g.single ?? null,
        customer: g.single ? linkedCustomer(g.group_id) : null,
      }));
    if (kind === "group") return chatted;
    const clash = (f: DemoFriend) => FRIENDS.filter((x) => x.account === f.account && x.name === f.name).length > 1;
    const friends = FRIENDS.filter((f) => {
      const r = rooms.find((x) => x.group.group_id === friendGid(f));
      const words = [f.name, f.corp ?? "", f.customer ?? "", ...(f.candidates ?? []), ...(f.groups ?? [])];
      return (!r || fresh(r)) && (!q || words.some((v) => v.toLowerCase().includes(q)));
    }).map((f): DirectoryGroup => {
      const g = rooms.find((x) => x.group.group_id === friendGid(f))?.group;
      return {
        channel: "wecom", group_id: friendGid(f), group_name: f.name, is_external_group: true, last_message_at: null,
        owner: null, handlers: g?.handlers ?? [], conversation_open: !!g?.conversation_open,
        single: friendSingle(f), friend_since: f.added, name_clash: clash(f),
        customer: f.customer ?? null, customer_candidates: f.candidates ?? [], friend_groups: f.groups ?? [],
      };
    });
    return [...chatted, ...friends];
  }

  if (path === "conversations/start" && method === "POST") {
    const f = FRIENDS.find((x) => friendGid(x) === data.group_id);
    if (f && !rooms.some((x) => x.group.group_id === friendGid(f))) {
      // 还没聊过的好友：开一个空会话，第一句由这个号发
      const fr = room("wecom", friendGid(f), f.name, true, 0);
      fr.group.single = friendSingle(f);
      fr.group.last_message_at = new Date().toISOString();
      fr.group.last_content = "还没聊过，发出第一句吧";
      IN_GROUP[friendGid(f)] = AGENTS.filter((a) => a.account_id === f.account).map((a) => a.agent_id);
      rooms.unshift(fr);
    }
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(String(data.channel), String(data.group_id)))!;
    const mate = r.group.handlers.find((h) => h.team_id === ME.team?.id);
    if (r.group.conversation_open && r.group.handlers.length && !mineIn(r) && (mate || !(r.teams ?? []).includes(ME.team?.id ?? "")))
      throw new MockHttpError(409, `${(mate ?? r.group.handlers[0]).name} 正在处理这个群，请他转给你`);
    return startIn(r);
  }

  if (path === "conversations/invite" && method === "POST") {
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(String(data.channel), String(data.group_id)))!;
    const teamId = data.team_id ? String(data.team_id) : data.side === "support" ? "team-bi" : "team-bi-ops";
    const team = teamBrief(teamId);
    if (!(r.teams ?? []).includes(teamId)) throw new MockHttpError(409, `这个群不用${team.name}处理`);
    if (!r.group.conversation_open) throw new MockHttpError(409, "这个群现在没有进行中的会话");
    const there = r.group.handlers.find((h) => h.team_id === teamId);
    if (there) throw new MockHttpError(409, `${there.name} 已经在处理${team.name}这边了`);
    const pick = data.staff_id
      ? STAFF.find((x) => x.id === data.staff_id)!
      : STAFF.filter((x) => x.team?.id === teamId).sort((a, b) => Number(b.online) - Number(a.online))[0];
    if (!pick) throw new MockHttpError(409, `${team.name}还没有人`);
    const h = hand(pick.name);
    r.group.handlers.push(h);
    const side = teamId === "team-bi" ? "support" : teamId === "team-bi-ops" ? "ops" : "team";
    (r.joins ??= []).push({
      id: `join${++seq}`, staff_name: pick.name, by_name: ME.name, kind: "invite", side, team_name: side === "team" ? team.name : null,
      from_name: null, reason: null, at: new Date().toISOString(),
    });
    return { id: h.id, name: h.name };
  }

  if (path === "conversations/assist" && method === "POST") {
    // 点名请同事协助：不占组的那一份，自己照常处理
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(String(data.channel), String(data.group_id)))!;
    if (!r.group.conversation_open) throw new MockHttpError(409, "这个群现在没有进行中的会话");
    const pick = STAFF.find((x) => x.id === data.staff_id)!;
    if (r.group.handlers.some((h) => h.id === pick.id)) throw new MockHttpError(409, `${pick.name} 已经在处理这个会话了`);
    const h = { ...hand(pick.name), team_id: null, team_name: null, side: null, assist: true };
    r.group.handlers.push(h);
    (r.joins ??= []).push({
      id: `join${++seq}`, staff_name: pick.name, by_name: ME.name, kind: "assist", side: "team", team_name: null,
      from_name: null, reason: null, at: new Date().toISOString(),
    });
    return { id: h.id, name: h.name };
  }

  if (path === "conversations/take-over" && method === "POST") {
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(String(data.channel), String(data.group_id)))!;
    if (!r.group.conversation_open) throw new MockHttpError(409, "这个群现在没有进行中的会话，直接发起就行");
    const hs = r.group.handlers;
    const old = mineIn(r) ? null : (hs.find((h) => h.team_id === ME.team?.id) ?? hs[0] ?? null);
    const previous = old ? { id: old.id, name: old.name } : null;
    const mine = { ...hand(ME.name), team_id: old?.team_id ?? ME.team?.id ?? null, team_name: old?.team_name ?? ME.team?.name ?? null };
    r.group.handlers = mineIn(r) ? hs : old ? hs.map((h) => (h.id === old.id ? mine : h)) : [...hs, mine];
    if (previous)
      (r.takeovers ??= []).push({ id: `take${++seq}`, by_name: ME.name, from_name: previous.name, at: new Date().toISOString() });
    return { previous };
  }

  if (path === "groups") {
    const view = query.get("view");
    return rooms
      .filter((r) => visibleTo(r))
      .map(summary)
      .filter((g) =>
        view === "todo"
          // 待处理：分给我、没结束的会话都在（回完了也在，等结束）；管理员另外看所有有待处理消息的群
          ? (g.conversation_open && g.handlers.some((h) => h.id === ME.id)) ||
            (g.pending_count > 0 && (ME.role === "admin" || !g.conversation_open))
          : view === "unassigned"
            ? g.conversation_open && !g.handlers.length
            : true,
      )
      .sort((a, b) => b.last_message_at.localeCompare(a.last_message_at))
      .sort((a, b) => (view === "todo" ? Number(a.pending_count === 0) - Number(b.pending_count === 0) : 0));
  }

  if (path === "groups/name" && method === "PUT") {
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(String(data.channel), String(data.group_id)));
    const name = String(data.name ?? "").trim();
    if (!r) return { channel: data.channel, group_id: data.group_id, name, duplicate: false };
    r.group.group_name = name;
    for (const i of r.items) i.message.group_name = name;
    const duplicate = rooms.some((x) => x !== r && x.group.group_name === name);
    return { channel: r.group.channel, group_id: r.group.group_id, name, duplicate };
  }

  if (path === "conversation") {
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(query.get("channel") ?? "", query.get("group_id") ?? ""));
    const paging = query.get("before") || query.get("after");
    return {
      items: r && !paging ? r.items.map(withSide) : [],
      has_more_before: false,
      has_more_after: false,
      outbox: (r?.outbox ?? []).map((t) => ({ ...t, own_account: ownTeam(r?.group.channel === "wecom" ? AGENTS.find((a) => a.agent_id === t.agent_id)?.team_id : null) })),
      ends: r?.ends ?? [],
      starts: r?.starts ?? [],
      takeovers: r?.takeovers ?? [],
      joins: r?.joins ?? [],
      duty_pair: r?.pair ? BI_PAIR : null,
      owner: r?.group.owner ?? null,
      handlers: r ? handlersOf(r) : [],
      handler_teams: (r?.teams ?? []).map(teamBrief),
      conversation_open: r?.group.conversation_open ?? false,
      started_by: r?.group.conversation_open ? (r.group.started_by ?? null) : null,
      single: r?.group.single ?? null,
    };
  }

  if (path === "conversation/search") {
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(query.get("channel") ?? "", query.get("group_id") ?? ""));
    const msgs = (r?.items ?? []).map((i) => i.message);
    const count = new Map<string, { name: string; count: number; last: string }>();
    for (const m of msgs) {
      const c = count.get(m.sender_id) ?? { name: m.sender_name ?? m.sender_id, count: 0, last: m.sent_at };
      c.count += 1;
      if (m.sent_at > c.last) c.last = m.sent_at;
      count.set(m.sender_id, c);
    }
    const senders = [...count.entries()]
      .sort((a, b) => b[1].last.localeCompare(a[1].last))
      .map(([sender_id, c]) => ({ sender_id, name: c.name, count: c.count }));
    const q = (query.get("q") ?? "").trim().toLowerCase();
    const who = query.get("sender_id");
    const start = query.get("start");
    const end = query.get("end");
    if (!q && !who && !start && !end) return { hits: [], has_more: false, senders };
    const day = (iso: string) => new Date(new Date(iso).getTime() + 8 * 3600_000).toISOString().slice(0, 10);
    const hits = msgs
      .filter((m) => !q || m.content.toLowerCase().includes(q) || (m.attachment?.filename ?? "").toLowerCase().includes(q))
      .filter((m) => !who || m.sender_id === who)
      .filter((m) => (!start || day(m.sent_at) >= start) && (!end || day(m.sent_at) <= end))
      .reverse();
    return { hits: hits.slice(0, 50), has_more: hits.length > 50, senders };
  }

  if (path === "conversation/members") {
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(query.get("channel") ?? "", query.get("group_id") ?? ""));
    return r && !r.group.single ? membersOf(r) : []; // 单聊没有 @
  }

  if (path === "groups/line-owner") {
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(String(data.channel), String(data.group_id)))!;
    const owner = STAFF.find((x) => x.id === data.owner_id);
    r.group.line_owners = { ...(r.group.line_owners ?? {}), [String(data.line)]: owner ? { id: owner.id, name: owner.name } : null };
    return {};
  }

  if (path === "groups/owner") {
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(String(data.channel), String(data.group_id)))!;
    const owner = STAFF.find((x) => x.id === data.owner_id);
    r.group.owner = owner ? { id: owner.id, name: owner.name } : null;
    if (r.group.conversation_open && !r.group.handlers.length && owner) r.group.handlers = [hand(owner.name)];
    return {};
  }

  if (path === "conversations/assign") {
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(String(data.channel), String(data.group_id)))!;
    const to = STAFF.find((x) => x.id === data.staff_id)!;
    const hs = r.group.handlers;
    if (hs.some((h) => h.id === to.id)) throw new MockHttpError(409, `${to.name} 已经在处理这个会话了`);
    const from = data.from_staff_id
      ? hs.find((h) => h.id === data.from_staff_id)
      : hs.find((h) => h.id === ME.id) ?? (hs.length === 1 ? hs[0] : hs.find((h) => h.team_id === to.team?.id));
    if (hs.length > 1 && !from) throw new MockHttpError(409, "这个会话有好几个人在处理，请选转走谁的那一份");
    const next = { ...hand(to.name), team_id: from?.team_id ?? to.team?.id ?? null, team_name: from?.team_name ?? to.team?.name ?? null };
    r.group.handlers = from ? hs.map((h) => (h.id === from.id ? next : h)) : [next];
    (r.joins ??= []).push({
      id: `join${++seq}`, staff_name: to.name, by_name: ME.name, kind: "transfer", side: "team", team_name: null,
      from_name: from?.name ?? null, reason: null, at: new Date().toISOString(),
    });
    return { id: to.id, name: to.name };
  }

  if (path === "conversations/end") {
    const r = rooms.find((x) => key(x.group.channel, x.group.group_id) === key(String(data.channel), String(data.group_id)))!;
    const hs = r.group.handlers;
    const meAssist = hs.some((h) => h.id === ME.id && h.assist);
    if (mineIn(r) && hs.length > 1 && (meAssist || hs.filter((h) => !h.assist).length > 1)) {
      // 几个组一起处理：只是我这边结束，别的组的人接着处理；协助的人结束只是自己退出
      const mine = hs.find((h) => h.id === ME.id);
      r.group.handlers = r.group.handlers.filter((h) => h.id !== ME.id);
      (r.joins ??= []).push({
        id: `join${++seq}`, staff_name: ME.name, by_name: ME.name, kind: "leave", side: "team",
        team_name: mine?.assist ? null : mine?.team_name ?? null, reason: mine?.assist ? "assist" : null, at: new Date().toISOString(),
      });
      return { id: `end${++seq}`, ended_by: null, ended_at: null, closed_count: 0, handed_to: r.group.handlers.map((h) => h.name).join("、") };
    }
    const open = r.items.filter((i) => i.suggestion && OPEN.includes(i.suggestion.status));
    for (const i of open) handled(i.suggestion!, "closed");
    r.outbox = r.outbox.filter((t) => t.status !== "failed" && t.status !== "cancelled");
    const end: ConversationEnd = {
      id: `end${++seq}`,
      ended_by: ME.name,
      ended_at: new Date().toISOString(),
      closed_count: open.length,
    };
    r.ends.push(end);
    r.group.conversation_open = false;
    r.group.handlers = [];
    r.group.started_by = null;
    return end;
  }

  // 建议卡上的文档截图存成附件（真实环境是后台去公开帮助文档下载）
  if (path === "attachments/from-url" && method === "POST") {
    const shot = DOC_SHOTS.indexOf(String(data.url));
    const att: Attachment = { id: `doc${++seq}`, filename: `文档截图${shot + 1}.png`, mime: "image/svg+xml", size: 48_000 };
    files.set(att.id, String(data.url));
    uploaded.set(att.id, att);
    return att;
  }

  if (path === "attachments" && method === "POST" && body instanceof FormData) {
    const file = body.get("file") as File;
    const att: Attachment = { id: `up${++seq}`, filename: file.name, mime: file.type || "application/octet-stream", size: file.size };
    files.set(att.id, URL.createObjectURL(file));
    return att;
  }

  if (path === "conversations/send") {
    const r = rooms.find((x) => x.group.group_id === data.group_id)!;
    // 群里没有进行中的会话：发出就是主动发起一次会话，归发消息的人
    if (!r.group.conversation_open) startIn(r);
    const by = senderFor(r, data.agent_id);
    const s = typeof data.suggestion_id === "string" ? findSuggestion(data.suggestion_id) : undefined;
    if (s) handled(s, "adopted").final_content = String(data.content ?? "");
    const mentions = (data.mentions as SendTask["mentions"]) ?? [];
    const dup = mentions.filter((x) => membersOf(r).find((m) => m.name === x.name)?.duplicate).map((x) => x.name);
    const quoted = r.items.find((i) => i.message.id === data.quote_message_id)?.message;
    const task: SendTask = {
      id: `t${++seq}`,
      suggestion_id: s?.id ?? null,
      content: String(data.content ?? ""),
      mentions,
      warning: null,
      attachments: ((data.attachment_ids as string[]) ?? []).map((id) => uploaded.get(id)!).filter(Boolean),
      status: "queued",
      error: null,
      created_by: ME.name,
      created_at: new Date().toISOString(),
      finished_at: null,
      agent_id: by?.agent_id ?? null,
      agent_label: by?.label ?? null,
      assigned_agent: by?.agent_id ?? null,
      handoff: null,
      quote: quoted ? briefOf(quoted, quoted.sender_name ?? "群成员") : null,
      quote_mode: null,
    };
    r.outbox.push(task);
    deliver(r, task, dup.length
      ? `「${dup[0]}」（群里有 2 个叫「${dup[0]}」的人，分不清是哪一个）没 @ 上，按普通文字发出，对方收不到 @ 提醒`
      : null);
    return task;
  }

  let hit = path.match(/^suggestions\/([^/]+)\/chat$/);
  if (hit) {
    const turns = chats.get(hit[1]) ?? [];
    if (method === "POST") {
      const now = new Date().toISOString();
      const said = String(data.content ?? "");
      await new Promise((r) => setTimeout(r, 1200));
      turns.push({ id: `ct${++seq}`, role: "staff", content: said, note: null, operator: ME.name, created_at: now });
      turns.push({
        id: `ct${++seq}`,
        role: "ai",
        content: `您好，${said.replace(/^让(他|她|客户)/, "麻烦您")}。如果还是不行，麻烦把报错截图和操作步骤发我们，我们马上帮您排查。`,
        note: turns.length > 2 ? null : "按你说的方案写的，没有加别的步骤",
        operator: ME.name,
        created_at: now,
      });
      chats.set(hit[1], turns);
    }
    return turns;
  }

  hit = path.match(/^suggestions\/([^/]+)\/side-done$/);
  if (hit && method === "POST") {
    const s = findSuggestion(hit[1])!;
    const side = sideOfStaff(ME.id) ?? "ops";
    s.sides_done = [...(s.sides_done ?? []), { side, by: ME.name, at: new Date().toISOString(), how: "skip" }];
    return s;
  }
  hit = path.match(/^suggestions\/([^/]+)\/reopen$/);
  if (hit) {
    const s = findSuggestion(hit[1])!;
    Object.assign(s, { status: "ready", auto_dismissed: false, handled_by: null, reopened_by: ME.name, merged_into: null, fold_note: null });
    return s;
  }

  if (path === "sender-aliases" && method === "POST") {
    const b = body as { sender_id: string; name: string };
    let masked: string | null = null;
    let changed = 0;
    for (const r of rooms)
      for (const it of r.items)
        if (it.message.sender_id === b.sender_id) {
          masked = masked ?? it.message.sender_name;
          Object.assign(it.message, { sender_name: b.name });
          changed++;
        }
    for (const r of rooms)
      for (const it of r.items)
        if (masked && it.message.content.includes("@" + masked)) {
          it.message.content = it.message.content.split("@" + masked).join("@" + b.name);
          changed++;
        }
    return { name: b.name, masked, changed };
  }
  if (path === "colleague-accounts" && method === "GET") return COLLEAGUES;
  if (path === "colleague-accounts/candidates") return COLLEAGUE_CANDIDATES;
  if (path === "colleague-accounts" && method === "POST") {
    const b = body as { sender_id: string; name: string };
    return { account: markDemoColleague(b.sender_id, b.name, true), closed: 3 };
  }
  if (path === "colleague-accounts/not-colleague" && method === "POST") {
    const b = body as { sender_id: string; name: string };
    return markDemoColleague(b.sender_id, b.name, false);
  }
  hit = path.match(/^colleague-accounts\/[^/]+\/(.+)$/);
  if (hit && method === "DELETE") {
    const i = COLLEAGUES.findIndex((c) => c.sender_id === decodeURIComponent(hit![1]));
    if (i >= 0) COLLEAGUES.splice(i, 1);
    return undefined;
  }
  hit = path.match(/^suggestions\/([^/]+)\/unused-reason$/);
  if (hit && method === "POST") {
    const s = findSuggestion(hit[1]);
    if (s) s.unused_reason = (data.reason as Suggestion["unused_reason"]) ?? null;
    return s;
  }
  if (path === "blind/mine") return blindItems.filter((b) => !b.verdict && !blindMoved.has(b.id));
  hit = path.match(/^blind\/([^/]+)\/move$/);
  if (hit && method === "POST") {
    blindMoved = new Set([...blindMoved, hit[1]]);
    return { id: hit[1], reviewer: data.line === "ed" ? "唐已杰" : "姜瑜", line: data.line };
  }
  hit = path.match(/^blind\/([^/]+)$/);
  if (hit && method === "POST") {
    const b = blindItems.find((x) => x.id === hit![1]);
    if (!b) throw new MockHttpError(404, "没有这条");
    Object.assign(b, { verdict: data.verdict, note: data.note ?? null });
    return { id: b.id, verdict: b.verdict, note: b.note, judged_at: new Date().toISOString() };
  }
  if (path === "blind/summary")
    return {
      weeks: [
        { week: "2026-12-14", total: 50, judged: 12, send: 4, tweak: 3, partial: 2, wrong: 2, unsure: 1, ai_cannot_rate: 4 / 11, adopted_rate: 0.12 },
        { week: "2026-12-07", total: 50, judged: 47, send: 15, tweak: 12, partial: 9, wrong: 8, unsure: 3, ai_cannot_rate: 17 / 44, adopted_rate: 0.1 },
      ],
      products: [
        { key: "bi", label: "有数", week: "2026-12-07", total: 24, judged: 23, send: 10, tweak: 7, partial: 3, wrong: 2, unsure: 1, ai_cannot_rate: 5 / 22 },
        { key: "ed", label: "数据中台", week: "2026-12-07", total: 20, judged: 18, send: 3, tweak: 4, partial: 5, wrong: 5, unsure: 1, ai_cannot_rate: 10 / 17 },
      ],
    };
  if (path === "blind/sample" && method === "POST") return { week: "2026-12-14", count: 0 };
  hit = path.match(/^gaps\/([^/]+)\/harvest$/);
  if (hit && method === "POST") {
    const g = demoGaps().find((x) => x.suggestion_id === hit![1]);
    if (!g) throw new MockHttpError(404, "没有这一轮");
    if (g.candidate && !["not_general", "declined"].includes(g.candidate.status)) throw new MockHttpError(409, "已经在知识库流程里");
    harvested.add(g.suggestion_id);
    return { ...g, candidate: { id: `c-h-${g.suggestion_id}`, status: "pending", question: g.question ?? g.customer_text } };
  }
  if (path === "gaps") {
    const view = query.get("view") ?? "todo";
    const kind = query.get("kind") ?? "all";
    const all = demoGaps()
      .map((g) => (harvested.has(g.suggestion_id) ? { ...g, candidate: { id: `c-h-${g.suggestion_id}`, status: "pending" as const, question: g.question ?? g.customer_text } } : g))
      .filter((g) => kind === "all" || (kind === "hedged" ? g.can_answer === false && !!g.final_content : g.confidence === "high"));
    const counts = { todo: 0, filled: 0, skipped: 0 } as Record<GapState, number>;
    for (const g of all) counts[g.state]++;
    return { items: all.filter((g) => view === "all" || g.state === view), counts };
  }

  if (path === "candidates/counts")
    return {
      pending_oldest_at: new Date(Date.now() - 3 * 86400_000).toISOString(),
      pending_overdue: true,
      mine: candidates.filter((c) => c.status === "proposed" && c.author === ME.name && !c.auto_state).length,
      pending: candidates.filter((c) => c.status === "pending" && c.author !== ME.name && c.confirmed_by !== ME.name).length,
      by_status: candidates.reduce<Record<string, number>>((o, c) => ({ ...o, [c.status]: (o[c.status] ?? 0) + 1 }), {}),
      observing: candidates.filter((c) => c.status === "proposed").length,
      auto: candidates.filter((c) => c.status === "approved" && c.auto_state === "auto").length,
    };

  if (path === "candidates") {
    const view = query.get("view") ?? "pending";
    const statuses: Record<string, string[]> = { proposed: ["proposed"], pending: ["pending"], approved: ["approved"], rejected: ["rejected", "retired"], skipped: ["not_general", "declined"] };
    return candidates.filter((c) => statuses[view].includes(c.status) && (view !== "proposed" || !query.get("author") || c.author === query.get("author")));
  }

  hit = path.match(/^candidates\/([^/]+)\/assign$/);
  if (hit) {
    const c = candidates.find((x) => x.id === hit![1])!;
    const to = STAFF.find((x) => x.id === data.staff_id);
    if (!to) throw new MockHttpError(422, "只能转给在用的技术支持");
    if (to.name === c.assignee) throw new MockHttpError(409, `这条已经分给${to.name}审核了`);
    return Object.assign(c, { assignee: to.name, assignee_id: to.id, review_assigned_by: ME.name, review_assigned_at: new Date().toISOString() });
  }

  hit = path.match(/^candidates\/([^/]+)\/(confirm|decline|approve|reject|retire)$/);
  if (hit) {
    const c = candidates.find((x) => x.id === hit![1])!;
    for (const k of ["title", "question", "answer", "branch", "kind", "module"] as const)
      if (typeof data[k] === "string") (c as unknown as Record<string, unknown>)[k] = data[k];
    const next = { confirm: "pending", decline: "declined", approve: "approved", reject: "rejected", retire: "retired" } as const;
    // 观察中的「保存修改」只改内容，照旧等自动收录
    if (!(hit[2] === "confirm" && c.status === "proposed" && c.auto_state === "observing")) c.status = next[hit[2] as keyof typeof next];
    const now = new Date().toISOString();
    if (hit[2] === "confirm") Object.assign(c, { confirmed_by: ME.name, confirmed_at: now });
    if (hit[2] === "approve" || hit[2] === "reject")
      Object.assign(c, { reviewer: ME.name, reviewed_at: now, card_id: c.branch === "知数" ? null : `bi-verified-wb-${c.id}` });
    for (const r of rooms)
      for (const i of r.items)
        if (i.suggestion?.candidate?.id === c.id)
          i.suggestion.candidate = { id: c.id, status: c.status, question: c.question, auto_state: c.auto_state, auto_due_at: c.auto_due_at };
    return c;
  }

  if (path === "upgrades" || path.startsWith("upgrades/")) {
    const bj = (iso: string) => new Date(iso).toLocaleString("sv-SE", { timeZone: "Asia/Shanghai" }).slice(5, 16);
    return handleUpgrades(path, query, method, data, {
      me: { id: ME.id, name: ME.name, role: ME.role, username: ME.username, team: ME.team?.name ?? null },
      teamOf: (name) => STAFF.find((x) => x.name === name)?.team?.name ?? null,
      groupName: (g) => rooms.find((r) => r.group.group_id === g)?.group.group_name ?? null,
      customerOf: linkedCustomer,
      quoteOf: (g, ids) => {
        const msgs = (rooms.find((r) => r.group.group_id === g)?.items ?? []).map((i) => i.message);
        const picked = ids.length ? msgs.filter((m) => ids.includes(m.id)) : msgs.filter((m) => m.from_customer).slice(-2);
        const said = picked.filter((m) => m.from_customer);
        return { quote: said.map((m) => `${m.sender_name} ${bj(m.sent_at ?? m.received_at)}：${m.content}`).join("\n"), ids: picked.map((m) => m.id) };
      },
    });
  }

  if (path === "help-videos" || path.startsWith("help-videos/")) return handleHelpVideos(path, method, data, ME.role === "admin");

  if (path === "tickets" || path.startsWith("tickets/")) {
    const out = handleTickets(path, query, method, data, (id) => uploaded.get(id));
    if (out !== undefined) return out;
  }

  if (path.startsWith("customers/")) {
    const out = handleCustomers(path, query, method, data, (g) => rooms.find((r) => r.group.group_id === g)?.group.group_name ?? null);
    if (out !== undefined) return out;
  }

  if (path.startsWith("ops/repurchase")) {
    const out = handleRepurchase(path, query, method, data);
    if (out !== undefined) return out;
  }

  if (path.startsWith("live/")) {
    const out = handleLive(path, query, ME.name);
    if (out !== undefined) return out;
  }

  if (path.startsWith("ops/metrics")) {
    const out = handleMetrics(path, method, query, data);
    if (out !== undefined) return out;
  }
  if (path.startsWith("ops/reports")) {
    const out = await handleReports(path, method, query, data);
    if (out !== undefined) return out;
  }
  if (path.startsWith("ops/")) {
    const out = handleOps(path, method);
    if (out !== undefined) return out;
  }

  if (path.startsWith("eval/")) {
    const out = handleEval(path, method, data, query);
    if (out !== undefined) return out;
  }

  if (path === "monitor" || path.startsWith("monitor/")) {
    const out = handleMonitor(path, method, data);
    if (out !== undefined) return out;
  }

  if (path === "stats/adoption") {
    const weeks = Number(query.get("weeks") ?? 8);
    const monday = new Date();
    monday.setDate(monday.getDate() - ((monday.getDay() + 6) % 7));
    const zero = (): AdoptionRow => ({
      operator: "全部", replied: 0, exact: 0, minor: 0, major: 0, unused: 0, via_chat: 0, missed: 0, dismissed: 0,
      knowledge_submitted: 0, knowledge_approved: 0, reviews: 0, answers: 0, adopted: 0, ack: 0, hold: 0, ask: 0, late: 0,
    });
    return {
      weeks: Array.from({ length: weeks }, (_, i) => {
        const d = new Date(monday);
        d.setDate(monday.getDate() - 7 * i);
        const people = i < 3 ? demoStats().map((p) => (i ? { ...p, exact: Math.max(0, p.exact - 2 * i), unused: p.unused + i, adopted: Math.max(0, (p.adopted ?? 0) - 2 * i) } : p)) : [];
        const total = zero();
        for (const p of people) for (const k of Object.keys(total) as (keyof AdoptionRow)[]) if (k !== "operator") (total[k] as number) += (p[k] as number | undefined) ?? 0;
        const week = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
        return { week, total, people };
      }),
    };
  }

  hit = path.match(/^suggestions\/([^/]+)\/(adopt|dismiss|regenerate|waive)$/);
  if (hit) {
    const s = findSuggestion(hit[1])!;
    if (hit[2] === "adopt") {
      handled(s, "adopted").final_content = String(data.content ?? "");
      return { suggestion: s, delivery: "copy", detail: "" };
    }
    if (hit[2] === "dismiss") handled(s, "dismissed");
    if (hit[2] === "waive") Object.assign(s, { awaiting_answer: false, waived_by: ME.name });
    if (hit[2] === "regenerate") {
      s.status = "generating";
      setTimeout(() => s.status === "generating" && (s.status = "ready"), 2500);
    }
    return s;
  }

  hit = path.match(/^send-tasks\/([^/]+)\/recall$/);
  if (hit) {
    const { task } = findTask(hit[1])!;
    recallIt(task);
    return task;
  }

  hit = path.match(/^send-tasks\/([^/]+)\/(resend|cancel|mark-manual-sent)$/);
  if (hit) {
    const found = findTask(hit[1])!;
    const { room: r, task } = found;
    if (hit[2] === "resend") {
      const by = senderFor(r, data.agent_id);
      task.status = "queued";
      task.error = null;
      if (by) Object.assign(task, { agent_id: by.agent_id, agent_label: by.label, assigned_agent: by.agent_id });
      deliver(r, task);
    } else if (hit[2] === "cancel") task.status = "cancelled";
    else r.outbox = r.outbox.filter((t) => t !== task);
    return task;
  }

  hit = path.match(/^messages\/([^/]+)\/fetch-media$/);
  if (hit) for (const r of rooms) for (const i of r.items) if (i.message.id === hit[1]) return i.message;

  return {};
}

const uploaded = new Map<string, Attachment>();

type DemoColleague = {
  channel: Channel; sender_id: string; name: string; added_by: string | null; created_at: string;
  is_colleague: boolean; source: "manual" | "auto"; reason: string | null;
};
const COLLEAGUES: DemoColleague[] = [
  { channel: "wecom", sender_id: "wmDemoColleagueA0123456789abcdefgh", name: "Strelizia", added_by: "管理员", created_at: "2026-11-28T14:00:00Z", is_colleague: true, source: "manual", reason: null },
  { channel: "wecom", sender_id: "wmDEMOjJ0x0000000000000000000000", name: "姜姜不吃姜", added_by: "自动识别", created_at: "2026-12-03T09:30:00Z", is_colleague: true, source: "auto", reason: "在 8 家客户的群里说过话" },
  { channel: "wecom", sender_id: "wmDemoColleagueE0123456789abcdefgh", name: "网易 陆宣任", added_by: "自动识别", created_at: "2026-12-03T09:30:00Z", is_colleague: true, source: "auto", reason: "名字里有「网易」" },
  { channel: "wecom", sender_id: "wmDemoColleagueF0123456789abcdefgh", name: "邱添-网易PM", added_by: "自动识别", created_at: "2026-12-03T09:30:00Z", is_colleague: true, source: "auto", reason: "名字里有「网易」" },
];
const COLLEAGUE_CANDIDATES = [
  { channel: "wecom" as Channel, sender_id: "wmDemoColleagueB0123456789abcdefgh", name: "智慧", groups: 4, customers: 4, messages: 25, last_at: "2026-12-03T07:44:00Z", reason: "在 4 个客户群里说过话" },
  { channel: "wecom" as Channel, sender_id: "wmDemoColleagueC0123456789abcdefgh", name: "bi技术支持-小易", groups: 1, customers: 1, messages: 2, last_at: "2026-11-27T15:40:00Z", reason: "名字里有「技术支持」" },
  { channel: "wecom" as Channel, sender_id: "wmDemoColleagueD0123456789abcdefgh", name: "李龙", groups: 3, customers: 1, messages: 80, last_at: "2026-12-03T09:03:00Z", reason: "在 3 个客户群里说过话" },
];

function markDemoColleague(sender_id: string, name: string, yes: boolean): DemoColleague {
  const i = COLLEAGUE_CANDIDATES.findIndex((c) => c.sender_id === sender_id);
  if (i >= 0) COLLEAGUE_CANDIDATES.splice(i, 1);
  let acc = COLLEAGUES.find((c) => c.sender_id === sender_id);
  if (!acc) {
    acc = { channel: "wecom", sender_id, name, added_by: null, created_at: "", is_colleague: yes, source: "manual", reason: null };
    COLLEAGUES.push(acc);
  }
  Object.assign(acc, { name: name || acc.name, added_by: ME.name, created_at: new Date().toISOString(), is_colleague: yes, source: "manual", reason: null });
  // 会话里这个人的消息跟着变
  for (const r of rooms) for (const it of r.items) if (it.message.sender_id === sender_id) it.message.from_customer = !yes;
  return acc;
}

export function installMock() {
  const real = window.fetch.bind(window);
  window.fetch = async (input, init) => {
    const raw = typeof input === "string" ? input : input instanceof URL ? input.href : input.url;
    const url = new URL(raw, location.href);
    const hit = url.pathname.match(/\/api\/(.+)$/);
    if (!hit) return real(input, init);
    let body: unknown = init?.body;
    if (typeof body === "string") {
      try {
        body = JSON.parse(body);
      } catch {
        /* 不是 JSON 就按原样处理 */
      }
    }
    let result: unknown;
    try {
      result = await handle(hit[1], url.searchParams, init?.method ?? "GET", body);
    } catch (e) {
      if (!(e instanceof MockHttpError)) throw e;
      return new Response(JSON.stringify({ detail: e.detail }), { status: e.status, headers: { "Content-Type": "application/json" } });
    }
    if (result === undefined) return new Response(null, { status: 204 });
    if (result instanceof Response) return result; // 下载文件之类不是 JSON 的
    if (hit[1] === "attachments") uploaded.set((result as Attachment).id, result as Attachment);
    // 深拷贝一份，页面拿到的数据不会被后面的模拟步骤悄悄改掉
    return new Response(JSON.stringify(result), { status: 200, headers: { "Content-Type": "application/json" } });
  };

  // 图片和文件的地址本来指向后台，演示里换成内存里的内容
  const patch = (root: ParentNode) => {
    root.querySelectorAll<HTMLImageElement>('img[src*="/api/attachments/"]').forEach((img) => {
      const data = files.get(img.getAttribute("src")!.split("/api/attachments/")[1].split("?")[0]);
      if (data) img.src = data;
    });
    root.querySelectorAll<HTMLImageElement>('img[src*="/scan/image"]').forEach((img) => {
      img.src = demoScanImage(Number(new URL(img.src, location.href).searchParams.get("seq")) || 1);
    });
    root.querySelectorAll<HTMLAnchorElement>('a[href*="/api/attachments/"]').forEach((a) => {
      const data = files.get(a.getAttribute("href")!.split("/api/attachments/")[1].split("?")[0]);
      if (data) a.href = data;
    });
  };
  new MutationObserver(() => patch(document)).observe(document.documentElement, { childList: true, subtree: true, attributes: true, attributeFilter: ["src"] });
}
