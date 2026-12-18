import { useCallback, useEffect, useRef, useState } from "react";
import { AUTH_REQUIRED, SEND_HELP, agentLabel, type AuthState, fetchAuthState, fetchCandidateCounts, fetchMe, fetchSendState, scanBlocking, type Channel, type DingTalkState, type FeishuState, type PopoState, type SendState, type Staff } from "./api";
import ScanDialog, { scanShort } from "./WecomScan";
import { scanFromHash } from "./SendAgents";
import Conversations from "./Conversations";
import EvalPage from "./EvalPage";
import KnowledgePage from "./KnowledgePage";
import Login, { Logo } from "./Login";
import StatsPage from "./StatsPage";
import TeamSettings from "./TeamSettings";
import UsagePage from "./UsagePage";
import TicketsPage from "./tickets/TicketsPage";
import { useVisibleInterval } from "./visible";
import { claimDrafts } from "./draft";
import { reloadToNewVersion, useNewVersion } from "./newVersion";
import { fetchTicketSummary } from "./tickets/api";
import OpsHub from "./ops/OpsHub";
import TasksPage from "./portal/tasks/TasksPage";
import CustomersPage from "./portal/customers/CustomersPage";
import NavPage from "./portal/nav/NavPage";
import DutyPage from "./portal/duty/DutyPage";
import ChangesPage from "./portal/changes/ChangesPage";
import EdTasksPage from "./portal/edtasks/EdTasksPage";
import DashboardPage from "./portal/dashboard/DashboardPage";
import HelpVideosPage from "./help/HelpVideosPage";
import LivePage from "./live/LivePage";
import { fetchTaskBadge } from "./portal/tasks/api";
import { fetchUpgradeAccess } from "./upgrades/api";
import { PortalError } from "./portal/api";
import { applyTheme, loadTheme, saveTheme, THEMES, type Theme } from "./theme";
import UserMenu from "./UserMenu";
import { DesktopAsk, useNewMessageAlerts } from "./NewMessageAlerts";

// 线条图标（24×24 视图，描边绘制）
const ICONS: Record<string, string> = {
  会话: "M4 5.5A2.5 2.5 0 0 1 6.5 3h11A2.5 2.5 0 0 1 20 5.5v8a2.5 2.5 0 0 1-2.5 2.5H10l-4.5 4v-4h0A1.5 1.5 0 0 1 4 14.5z",
  会话监控: "M2.5 12S6 5.5 12 5.5 21.5 12 21.5 12 18 18.5 12 18.5 2.5 12 2.5 12zM12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6z",
  工单: "M7 3h10a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zM9 8h6M9 12h6M9 16h3",
  售后任务: "M10 6h10M10 12h10M10 18h10M3.5 6l1.5 1.5L7.5 5M3.5 12l1.5 1.5 2.5-2.5M3.5 18l1.5 1.5 2.5-2.5",
  客户资料: "M4 20V6.5A1.5 1.5 0 0 1 5.5 5H11v15M11 20V9.5A1.5 1.5 0 0 1 12.5 8h6A1.5 1.5 0 0 1 20 9.5V20M3 20h18M7 9h1M7 12.5h1M7 16h1M14.5 12h2M14.5 15.5h2",
  值班排班: "M7 3v3M17 3v3M4 9h16M5.5 5h13A1.5 1.5 0 0 1 20 6.5v12a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 18.5v-12A1.5 1.5 0 0 1 5.5 5zM8 13h2M14 13h2M8 16.5h2",
  目标看板: "M4 4h7v7H4zM13 4h7v4h-7zM13 10h7v10h-7zM4 13h7v7H4z",
  ED运维任务: "M9 5H7.5A1.5 1.5 0 0 0 6 6.5v13A1.5 1.5 0 0 0 7.5 21h9a1.5 1.5 0 0 0 1.5-1.5v-13A1.5 1.5 0 0 0 16.5 5H15M9.5 3h5a.5.5 0 0 1 .5.5V6a.5.5 0 0 1-.5.5h-5A.5.5 0 0 1 9 6V3.5a.5.5 0 0 1 .5-.5zM9 13.5l2 2 4-4",
  BI运维任务: "M12 16V8M8.5 11.5 12 8l3.5 3.5M5.5 4h13A1.5 1.5 0 0 1 20 5.5v13a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 18.5v-13A1.5 1.5 0 0 1 5.5 4z",
  知识库: "M4 5a2 2 0 0 1 2-2h5v18H6a2 2 0 0 1-2-2zM13 3h5a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-5z",
  采纳统计: "M4 19h16M7 16v-4M12 16V8M17 16v-6",
  评测: "M9 4h6M10 4v5.5L5.2 17.4A1.7 1.7 0 0 0 6.7 20h10.6a1.7 1.7 0 0 0 1.5-2.6L14 9.5V4M7.5 14h9",
  积分排名: "M5 20V11M12 20V5M19 20v-6",
  内部导航: "M12 21a9 9 0 1 0 0-18 9 9 0 0 0 0 18zM15.5 8.5l-2 5-5 2 2-5z",
  操作演示: "M5.5 4h13A1.5 1.5 0 0 1 20 5.5v10a1.5 1.5 0 0 1-1.5 1.5h-13A1.5 1.5 0 0 1 4 15.5v-10A1.5 1.5 0 0 1 5.5 4zM9 20.5h6M10.5 8.2v4.6l4-2.3z",
  运营看板: "M4 4v16h16M8 15l3.5-4 3 2.5L20 7",
  模型用量: "M4 16a8 8 0 1 1 16 0M12 16l3.5-4.5M3 20h18",
  收起: "M15 6l-6 6 6 6",
  展开: "M9 6l6 6-6 6",
  团队设置:
    "M16 19v-1.5a3.5 3.5 0 0 0-3.5-3.5h-5A3.5 3.5 0 0 0 4 17.5V19M10 10.5a3 3 0 1 0 0-6 3 3 0 0 0 0 6zM20 19v-1.5a3.5 3.5 0 0 0-2.5-3.35M15.5 4.6a3 3 0 0 1 0 5.8",
};

type Page = "会话" | "会话监控" | "工单" | "售后任务" | "客户资料" | "值班排班" | "目标看板" | "ED运维任务" | "BI运维任务" | "知识库" | "采纳统计" | "评测" | "内部导航" | "操作演示" | "运营看板" | "模型用量" | "团队设置";
const PAGES: Page[] = ["会话", "会话监控", "工单", "售后任务", "客户资料", "值班排班", "目标看板", "ED运维任务", "BI运维任务", "知识库", "采纳统计", "评测", "内部导航", "操作演示", "运营看板", "模型用量", "团队设置"];
const MAIN_PAGES: Page[] = ["会话", "会话监控", "工单", "售后任务", "客户资料", "值班排班", "目标看板", "ED运维任务", "BI运维任务", "知识库", "采纳统计", "评测", "内部导航", "操作演示"];
const ADMIN_PAGES: Page[] = ["运营看板", "模型用量", "团队设置"];
// 开发：只有运营看板（不接会话、不接工单，别的页面后台也不让进）
const DEV_PAGES: Page[] = ["运营看板"];
const SOON = ["积分排名"];
const HASH: Record<Page, string> = { 会话: "", 会话监控: "#live", 工单: "#tickets", 售后任务: "#tasks", 客户资料: "#customers", 值班排班: "#duty", 目标看板: "#ed-dashboard", ED运维任务: "#ed-tasks", BI运维任务: "#bi-changes", 知识库: "#knowledge", 采纳统计: "#stats", 评测: "#eval", 内部导航: "#nav", 操作演示: "#help", 运营看板: "#metrics", 模型用量: "#usage", 团队设置: "#team" };

/** 地址对应哪一页；认不出的返回 null */
function pageOfHash(hash: string): Page | null {
  if (!hash) return "会话";
  if (hash === "#repurchase" || hash === "#renewal" || hash === "#support" || hash === "#issues" || hash.startsWith("#issues/") || hash === "#report" || hash.startsWith("#report/")) return "运营看板";
  if (hash.startsWith("#tickets/")) return "工单";
  if (hash.startsWith("#team/")) return "团队设置";
  if (hash.startsWith("#ed-tasks/")) return "ED运维任务";
  if (hash.startsWith("#bi-changes/")) return "BI运维任务";
  if (hash.startsWith("#customers?")) return "客户资料";
  if (hash.startsWith("#help/")) return "操作演示";
  return PAGES.find((p) => HASH[p] && HASH[p] === hash) ?? null;
}
const pageFromHash = (): Page => pageOfHash(location.hash) ?? "会话";

// 左侧导航默认收起成只有图标的窄条，展开/收起记在浏览器里
const NAV_KEY = "nav-expanded";

function loadNavExpanded(): boolean {
  try {
    return localStorage.getItem(NAV_KEY) === "1";
  } catch {
    return false;
  }
}

function saveNavExpanded(expanded: boolean) {
  try {
    localStorage.setItem(NAV_KEY, expanded ? "1" : "0");
  } catch {
    /* 浏览器禁用存储时忽略 */
  }
}

function Icon({ d }: { d: string }) {
  return (
    <svg className="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
      <path d={d} />
    </svg>
  );
}

/**
 * 只能用网易账号登录时，当前网址（比如 http://IP:端口）和登记的回调网址不是同一个，就换到登记的网址，路径、#页面保持不变。
 * 换了返回 true（页面正在跳走）。
 */
function moveToSsoSite(s: AuthState): boolean {
  if (s.password_login || !s.sso_login_url) return false;
  let site: string;
  try {
    site = new URL(s.sso_login_url, location.href).origin;
  } catch {
    return false;
  }
  if (site === location.origin) return false;
  location.replace(site + location.pathname + location.search + location.hash);
  return true;
}

export default function App() {
  const [auth, setAuth] = useState<"loading" | "login" | "setup" | "in">("loading");
  const [authInfo, setAuthInfo] = useState<AuthState | null>(null);
  const [me, setMe] = useState<Staff | null>(null);
  const [page, setPageState] = useState<Page>(pageFromHash);
  const [knowledgeBadge, setKnowledgeBadge] = useState(0);
  const [ticketBadge, setTicketBadge] = useState({ mine: 0, overdue: 0 });
  const [taskBadge, setTaskBadge] = useState(0);
  const [upgradeBadge, setUpgradeBadge] = useState(0);
  // 旧运维门户没接上、旧系统里没有这个人时，不再一直问
  const [taskBadgeOn, setTaskBadgeOn] = useState(true);
  // 要打开的工单（#tickets/<id> 链接、会话页点进来）；跳回聊天时要打开的群和放进输入框的回复
  const [ticketOpen, setTicketOpen] = useState<{ id: string; key: number } | null>(() =>
    location.hash.startsWith("#tickets/") ? { id: decodeURIComponent(location.hash.slice(9)), key: 0 } : null,
  );
  const [chatJump, setChatJump] = useState<{ channel: Channel; group_id: string; reply?: string; key: number } | null>(null);
  const [theme, setTheme] = useState<Theme>(loadTheme);
  const [navExpanded, setNavExpanded] = useState(loadNavExpanded);
  const [toast, setToast] = useState<string | null>(null);
  const [sendState, setSendState] = useState<SendState | null>(null);
  // 发送电脑上的企业微信要扫码：管理员、这个号的手机持有人点顶部的提示（或泡泡里的 #team/scan/<电脑> 链接）直接看二维码
  const [scanFor, setScanFor] = useState<string | null>(scanFromHash);
  const toastTimer = useRef<ReturnType<typeof setTimeout>>();
  const newVersion = useNewVersion(); // 上线了新版网页：后台标签页自己刷新，看着的页面顶部提示
  // 开发只看运营看板：会话、工单、知识库、发送状态这些都不取
  const dev = me?.role === "developer";
  const working = auth === "in" && !!me && !dev;

  const notify = useCallback((text: string) => {
    setToast(text);
    clearTimeout(toastTimer.current);
    toastTimer.current = setTimeout(() => setToast(null), 3000);
  }, []);

  useEffect(() => {
    const open = () => {
      const id = scanFromHash();
      if (id) setScanFor(id);
    };
    window.addEventListener("hashchange", open);
    return () => window.removeEventListener("hashchange", open);
  }, []);

  // 页面里点了别的页的链接（目标看板里「查看」一条任务、一家客户的环境），或浏览器后退前进：跟着地址换页
  useEffect(() => {
    const sync = () => {
      const p = pageOfHash(location.hash);
      if (p) setPageState(p);
    };
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);

  // 刷新页面时停在原来的页面；带页签的页面（运营看板、ED运维任务）听地址变化，从左侧点进来回到第一个页签
  const setPage = useCallback((p: Page) => {
    setPageState(p);
    history.replaceState(null, "", HASH[p] || location.pathname + location.search);
    window.dispatchEvent(new HashChangeEvent("hashchange"));
  }, []);

  const signedIn = (m: Staff) => {
    claimDrafts(m.id); // 登录过期后换了人登录：上一个人没发的草稿不能留给这个人
    setMe(m);
    setAuth("in");
  };

  // 打开时看有没有登录；没有的话，还没设过管理员就先设管理员。顺便看开没开公司单点登录
  useEffect(() => {
    const state = fetchAuthState().then((s) => {
      setAuthInfo(s);
      return s;
    });
    state.catch(() => {}); // 已登录时不用它，取不到也不报错
    // 只能用网易账号登录时，从 IP 等别的地址打开要先换到登记的网址（公司登录只回那里，登录也只记在那里）
    const moved = state.then(moveToSsoSite, () => false);
    fetchMe()
      .then((m) => moved.then((away) => !away && signedIn(m)))
      .catch(() =>
        moved.then((away) => {
          if (away) return;
          state.then((s) => setAuth(s.needs_setup ? "setup" : "login")).catch(() => setAuth("login"));
        }),
      );
  }, []);

  // 任何接口说没登录（过期、被停用），回到登录页
  useEffect(() => {
    const out = () => {
      setMe(null);
      setPage("会话");
      setAuth("login");
    };
    window.addEventListener(AUTH_REQUIRED, out);
    return () => window.removeEventListener(AUTH_REQUIRED, out);
  }, []);

  // 角色、分组可能被管理员改了，定时取一次（标签页切到后台时不取，切回来补取）
  const loadMe = useCallback(() => {
    fetchMe().then(setMe).catch(() => {});
  }, []);
  useVisibleInterval(loadMe, 60_000, auth === "in");

  // 知识库角标：等我审核的（AI 拿不准、转人工的）+ 早期版本等我确认的
  const loadCounts = useCallback(() => {
    fetchCandidateCounts()
      .then((c) => setKnowledgeBadge(c.mine + c.pending))
      .catch(() => setKnowledgeBadge(0));
  }, []);

  // 一分钟数一次：每次要把全部候选知识过一遍，30 秒一次时占后台近一成 CPU（12-16）；知识库页里审核完会马上重数
  useVisibleInterval(loadCounts, 60_000, working);

  // 工单红点：分给我还没接的、快超时或已超时的、待回复客户的、客户回了的；组长和管理员加上自己管的组里超时的
  const loadTickets = useCallback(() => {
    fetchTicketSummary()
      .then((c) => setTicketBadge({ mine: c.attention, overdue: c.team_overdue }))
      .catch(() => setTicketBadge({ mine: 0, overdue: 0 }));
  }, []);

  useVisibleInterval(loadTickets, 20_000, working);

  // 售后任务红点：指给我、还没认领的任务（数据在旧运维门户）
  const loadTaskBadge = useCallback(() => {
    fetchTaskBadge()
      .then(setTaskBadge)
      .catch((e) => {
        setTaskBadge(0);
        if (e instanceof PortalError && (e.status === 503 || e.status === 403)) setTaskBadgeOn(false);
      });
  }, []);

  useVisibleInterval(loadTaskBadge, 60_000, working && taskBadgeOn);

  // BI运维任务红点：等 BI 运维审批的升级申请（只有 BI 运维的人有数）
  const loadUpgradeBadge = useCallback(() => {
    fetchUpgradeAccess()
      .then((a) => setUpgradeBadge(a.can_approve ? a.pending_count : 0))
      .catch(() => setUpgradeBadge(0));
  }, []);

  useVisibleInterval(loadUpgradeBadge, 60_000, working);

  const openTicket = useCallback((id: string) => {
    setTicketOpen({ id, key: Date.now() });
    setPage("工单");
  }, [setPage]);

  const openChat = useCallback((channel: Channel, group_id: string, reply?: string) => {
    setChatJump({ channel, group_id, reply, key: Date.now() });
    setPage("会话");
  }, [setPage]);

  // 工作台不在眼前时，分给我的会话来了新消息：标签页标题和图标上显示数字，可选桌面通知、提示音
  useNewMessageAlerts(working, openChat);

  const loadSendState = useCallback(() => {
    fetchSendState()
      .then(setSendState)
      .catch(() => setSendState(null));
  }, []);

  useVisibleInterval(loadSendState, 10_000, working);

  useEffect(() => {
    applyTheme(theme);
    saveTheme(theme);
  }, [theme]);

  const toggleNav = () => {
    const next = !navExpanded;
    setNavExpanded(next);
    saveNavExpanded(next);
  };

  if (auth === "loading") return <div className="auth-page" />;
  if (auth !== "in" || !me) {
    return (
      <Login
        setup={auth === "setup"}
        ssoUrl={authInfo?.sso_login_url ?? null}
        passwordLogin={authInfo?.password_login ?? true}
        onDone={signedIn}
      />
    );
  }

  const admin = me.role === "admin";
  const current: Page = dev ? "运营看板" : ADMIN_PAGES.includes(page) && !admin ? "会话" : page;
  const mainPages = dev ? DEV_PAGES : MAIN_PAGES;
  // 管理员看到所有要扫码的；同事只看到手机在自己手上的那台
  const mayScan = (a: { holder_id?: string | null }) => admin || (!!a.holder_id && a.holder_id === me.id);
  const needScan = (sendState?.agents ?? []).filter((a) => mayScan(a) && a.online !== false && scanBlocking(a.scan));
  const closeScan = () => {
    setScanFor(null);
    if (location.hash.startsWith("#team/scan/")) history.replaceState(null, "", admin ? "#team" : location.pathname + location.search);
  };

  return (
    <div className="layout">
      <aside className={navExpanded ? "" : "collapsed"}>
        <h1 title={navExpanded ? undefined : "售后工作台"}>
          <Logo />
          <span className="brand">售后工作台</span>
        </h1>
        <nav>
          {mainPages.map((p) => (
            <a key={p} href={HASH[p] || "#"} className={current === p ? "active" : ""} title={navExpanded ? undefined : p} onClick={(e) => {
              e.preventDefault();
              setPage(p);
            }}>
              <Icon d={ICONS[p]} />
              <span>{p}</span>
              {p === "知识库" && knowledgeBadge > 0 && (
                <small className="nav-badge" title="等你审核的知识（AI 拿不准的）">{knowledgeBadge}</small>
              )}
              {p === "售后任务" && taskBadge > 0 && (
                <small className="nav-badge" title="指给你、还没认领的售后任务">{taskBadge}</small>
              )}
              {p === "BI运维任务" && upgradeBadge > 0 && (
                <small className="nav-badge" title="等你审批的升级申请">{upgradeBadge}</small>
              )}
              {p === "工单" && ticketBadge.mine + ticketBadge.overdue > 0 && (
                <small
                  className="nav-badge"
                  title={[
                    ticketBadge.mine > 0 && `你手上要处理的 ${ticketBadge.mine} 张：分给你还没接的、快超时或已超时的、待回复客户的、客户回了的`,
                    ticketBadge.overdue > 0 && `你管的组里已超时的 ${ticketBadge.overdue} 张（不在你手上，提醒你盯一下）`,
                  ]
                    .filter(Boolean)
                    .join("\n")}
                >
                  {ticketBadge.mine + ticketBadge.overdue}
                </small>
              )}
            </a>
          ))}
          {!dev && SOON.map((label) => (
            <a key={label} className="disabled" title={navExpanded ? "即将上线" : `${label}（即将上线）`}>
              <Icon d={ICONS[label]} />
              <span>{label}</span>
              <small className="soon">即将上线</small>
            </a>
          ))}
        </nav>
        <nav className="nav-bottom">
          {admin &&
            ADMIN_PAGES.map((p) => (
              <a key={p} href={HASH[p]} className={current === p ? "active" : ""} title={navExpanded ? undefined : p} onClick={(e) => {
                e.preventDefault();
                setPage(p);
              }}>
                <Icon d={ICONS[p]} />
                <span>{p}</span>
              </a>
            ))}
          <a className="nav-toggle" role="button" title={navExpanded ? "收起导航" : "展开导航"} aria-expanded={navExpanded} tabIndex={0} onClick={toggleNav} onKeyDown={(e) => {
            if (e.key === "Enter" || e.key === " ") {
              e.preventDefault();
              toggleNav();
            }
          }}>
            <Icon d={ICONS[navExpanded ? "收起" : "展开"]} />
            <span>收起导航</span>
          </a>
        </nav>
      </aside>
      <main>
        <header>
          <h2>{current}</h2>
          {current === "会话" && sendState && (sendState.enabled || sendState.feishu?.enabled || sendState.popo?.enabled || sendState.dingtalk?.logged_in) && (
            <div className="send-indicators">
              {sendState.enabled && <SendIndicator state={sendState} />}
              {sendState.feishu?.enabled && <FeishuIndicator state={sendState.feishu} />}
              {sendState.popo?.enabled && <PopoIndicator state={sendState.popo} />}
              {/* 钉钉账号登录前不显示，免得开通期间大家都看到一个「没登录」 */}
              {sendState.dingtalk?.logged_in && <DingTalkIndicator state={sendState.dingtalk} />}
            </div>
          )}
          {needScan.length > 0 && (
            <button
              className="scan-alert"
              title="发送电脑上的企业微信要用手机扫码，扫之前这台发不了消息。点开看二维码"
              onClick={() => setScanFor(needScan[0].agent_id)}
            >
              <i />
              {agentLabel(needScan[0])} {scanShort(needScan[0].scan!)}
              {needScan.length > 1 && `（还有 ${needScan.length - 1} 台）`}，点这里扫码
            </button>
          )}
          <div className="header-tools">
            <div className="theme-switch" role="radiogroup" aria-label="界面风格" title="切换界面风格">
              {THEMES.map((t) => (
                <button key={t.key} role="radio" aria-checked={theme === t.key} className={theme === t.key ? "on" : ""} onClick={() => setTheme(t.key)}>
                  <i className={t.key} />
                  {t.label}
                </button>
              ))}
            </div>
            <UserMenu
              me={me}
              canChangePassword={authInfo?.password_login ?? false}
              onChange={setMe}
              onLogout={() => {
                // 公司登录站点设了跳过二步确认时，一起退出公司登录，不然再点「用网易账号登录」会直接进来
                if (authInfo?.sso_logout_url) {
                  location.href = authInfo.sso_logout_url;
                  return;
                }
                setMe(null);
                setPage("会话");
                setAuth("login");
              }}
              notify={notify}
            />
          </div>
        </header>
        {current === "会话" && <DesktopAsk admin={admin} notify={notify} />}
        {/* 会话页切走时保留（选中的群、正在写的回复都还在）；开发没有会话页 */}
        {!dev && <div className={`page ${current === "会话" ? "" : "hidden"}`}>
          <Conversations
            me={me}
            active={current === "会话"}
            canAutoSend={(c) =>
              c === "wecom"
                ? !!sendState?.ready
                : c === "feishu"
                  ? !!sendState?.feishu?.ready
                  : c === "popo"
                    ? !!sendState?.popo?.ready
                    : !!sendState?.dingtalk?.ready
            }
            notify={notify}
            onOpenKnowledge={() => setPage("知识库")}
            onKnowledgeChanged={loadCounts}
            jump={chatJump}
            onOpenTicket={openTicket}
            onTicketsChanged={loadTickets}
          />
        </div>}
        {current === "会话监控" && <LivePage me={me} onOpenChat={openChat} />}
        {current === "工单" && (
          <TicketsPage me={me} notify={notify} open={ticketOpen} onOpenChat={openChat} onChanged={loadTickets} />
        )}
        {current === "售后任务" && <TasksPage notify={notify} onChanged={loadTaskBadge} />}
        {current === "客户资料" && <CustomersPage notify={notify} />}
        {current === "值班排班" && <DutyPage />}
        {current === "目标看板" && <DashboardPage />}
        {current === "ED运维任务" && <EdTasksPage notify={notify} />}
        {current === "BI运维任务" && <ChangesPage notify={notify} onOpenChat={(c, g) => openChat(c, g)} onUpgradesChanged={loadUpgradeBadge} />}
        {current === "内部导航" && <NavPage notify={notify} />}
        {current === "操作演示" && <HelpVideosPage admin={admin} notify={notify} />}
        {current === "知识库" && <KnowledgePage me={me.name} admin={admin} notify={notify} onCountsChanged={loadCounts} />}
        {current === "采纳统计" && <StatsPage />}
        {current === "评测" && <EvalPage me={me} notify={notify} />}
        {current === "运营看板" && <OpsHub onOpenChat={(c, g) => openChat(c, g)} />}
        {current === "模型用量" && <UsagePage notify={notify} />}
        {current === "团队设置" && <TeamSettings me={me} notify={notify} />}
      </main>
      {scanFor && !dev && <ScanDialog agentId={scanFor} notify={notify} onClose={closeScan} canView={mayScan} />}
      {toast && <div className="toast">{toast}</div>}
      {newVersion && (
        <button className="new-version" onClick={() => reloadToNewVersion()}>
          工作台有新版本，<b>点这里刷新</b>
        </button>
      )}
    </div>
  );
}

/** 泡泡公用账号能不能用：能用就能在工作台里直接回到泡泡群和私聊 */
function PopoIndicator({ state }: { state: PopoState }) {
  // 顶部一排放不下账号名字（笔记本上会挤成两行），名字放在悬停说明里
  const text = state.ready ? "泡泡账号在线" : `泡泡账号${state.detail ? `：${state.detail}` : "没连上：泡泡里的消息发不出去"}`;
  const groups = state.receive_groups;
  const tip = [
    `回复由「${state.account_name}」直接发出，不经过发送电脑`,
    "没开通收全部消息的群，只收得到 @ 它的消息",
    state.ready ? "" : `发不出去时，${SEND_HELP}`,
    groups === "none" ? "群消息暂未接入" : Array.isArray(groups) ? `目前接入 ${groups.length} 个群` : "",
    state.p2p_enabled ? "" : "私聊暂未接入",
    state.allow_groups?.length ? `上线测试中，目前只往 ${state.allow_groups.length} 个测试群发` : "",
    state.last_event_at ? `最近收到泡泡消息：${new Date(state.last_event_at).toLocaleString()}` : "",
  ].filter(Boolean).join("\n");
  return (
    <span className={`send-indicator ${state.ready ? "on" : "off"}`} title={tip}>
      <i />
      <span className="si-text">{text}</span>
    </span>
  );
}

/** 飞书机器人连没连上：连着就能在工作台里直接发到飞书群 */
function FeishuIndicator({ state }: { state: FeishuState }) {
  const name = state.bot_name ? `（${state.bot_name}）` : "";
  const text = state.ready ? `飞书机器人在线${name}` : `飞书机器人${state.detail ? `：${state.detail}` : "没连上：飞书群的消息发不出去"}`;
  const tip = [
    "飞书群的回复由机器人直接发出，不经过发送电脑",
    state.ready ? "" : `发不出去时，${SEND_HELP}`,
    state.mode_note || (state.mode === "poll" ? "和七鱼并行：每十几秒读一次群消息，比实时晚一点" : ""),
    state.allow_chats?.length ? `上线测试中，目前只往 ${state.allow_chats.length} 个测试群发` : "",
    state.last_event_at ? `最近收到飞书消息：${new Date(state.last_event_at).toLocaleString()}` : "",
  ].filter(Boolean).join("\n");
  return (
    <span className={`send-indicator ${state.ready ? "on" : "off"}`} title={tip}>
      <i />
      <span className="si-text">{text}</span>
    </span>
  );
}

/** 工作台的钉钉账号在不在线：在线就能在工作台里直接以这个账号发到钉钉群 */
function DingTalkIndicator({ state }: { state: DingTalkState }) {
  const name = state.account_name ? `（${state.account_name}）` : "";
  const text = state.ready
    ? `钉钉账号在线${name}`
    : `钉钉账号${name}${state.detail ? `：${state.detail}` : "没连上：钉钉群的消息发不出去"}`;
  const tip = [
    "钉钉群的回复以这个钉钉账号本人的名义直接发出，不经过发送电脑",
    state.ready ? "" : `发不出去时，${SEND_HELP}`,
    state.corp_name ? `所属组织：${state.corp_name}` : "",
    state.allow_chats?.length ? `上线测试中，目前只往 ${state.allow_chats.length} 个测试群发` : "",
    state.last_event_at ? `最近收到钉钉消息：${new Date(state.last_event_at).toLocaleString()}` : "",
  ].filter(Boolean).join("\n");
  return (
    <span className={`send-indicator ${state.ready ? "on" : "off"}`} title={tip}>
      <i />
      <span className="si-text">{text}</span>
    </span>
  );
}

function SendIndicator({ state }: { state: SendState }) {
  const ready = state.agents.filter((a) => a.wecom_ready);
  const notReady = state.agents.filter((a) => !a.wecom_ready);
  let text = "发消息用的企业微信没连上：企业微信群的消息发不出去";
  // 几台一起在线时只报台数，各是哪个号鼠标停上去看
  if (state.ready) text = ready.length > 1 ? `${ready.length} 台发送电脑在线` : `发送电脑在线（${agentLabel(ready[0])}）`;
  else if (notReady[0]) text = `发送电脑：${notReady[0].detail || "企业微信未就绪"}`;
  // 有的在线、有的企业微信没就绪：鼠标停上去能看到是哪台
  const detail = state.agents
    .map((a) => `${agentLabel(a)}${a.team_name ? ` · ${a.team_name}` : ""}：${a.wecom_ready ? "可以发送" : a.detail || "企业微信未就绪"}`)
    .join("\n");
  return (
    <span
      className={`send-indicator ${state.ready ? "on" : "off"}`}
      title={`电脑端发送程序操作企业微信客户端，把确认后的消息发到群里${detail ? `\n${detail}` : ""}${state.ready ? "" : `\n发不出去时，${SEND_HELP}`}`}
    >
      <i />
      <span className="si-text">
        {text}
        {state.ready && notReady.length > 0 && <small className="send-indicator-more">，{notReady.length} 台没就绪</small>}
      </span>
    </span>
  );
}
