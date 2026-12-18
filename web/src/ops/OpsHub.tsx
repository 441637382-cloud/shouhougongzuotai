import { useEffect, useState } from "react";
import type { Channel } from "../api";
import OpsDashboard from "./OpsDashboard";
import OpsRepurchase from "./repurchase";
import RenewalPage from "./renewal/RenewalPage";
import MetricsPage from "./metrics/MetricsPage";
import IssuesPage from "./metrics/IssuesPage";
import ReportPage from "./report/ReportPage";

type Tab = "metrics" | "issues" | "report" | "support" | "repurchase" | "renewal";
const HASHES: Record<Tab, string> = { metrics: "#metrics", issues: "#issues", report: "#report", support: "#support", repurchase: "#repurchase", renewal: "#renewal" };
const tabOf = (hash: string): Tab =>
  hash === "#repurchase" ? "repurchase"
    : hash === "#renewal" ? "renewal"
    : hash === "#support" ? "support"
    : hash.startsWith("#issues") ? "issues"
    : hash.startsWith("#report") ? "report"
    : "metrics";
const LABELS: [Tab, string][] = [["metrics", "运营指标"], ["issues", "客户问题清单"], ["report", "维保报告"], ["support", "智能客服"], ["repurchase", "客户复购跟进"], ["renewal", "维保到期跟进"]];

/** 运营看板：工作台运营指标（#metrics，从左侧点进来的第一页）、客户问题清单（#issues/客户名）、维保报告（#report/客户名/报告）、
 * 智能客服、客户复购跟进（地址沿用旧看板的 #support / #repurchase）、维保到期跟进（#renewal） */
export default function OpsHub({ onOpenChat }: { onOpenChat?: (channel: Channel, groupId: string) => void } = {}) {
  const [tab, setTab] = useState<Tab>(() => tabOf(location.hash));
  useEffect(() => {
    const sync = () => setTab(tabOf(location.hash));
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);
  const go = (t: Tab) => {
    // 回到客户问题清单时留在刚才看的客户
    if (!(t === "issues" && location.hash.startsWith("#issues/")) && !(t === "report" && location.hash.startsWith("#report/")))
      history.replaceState(null, "", HASHES[t]);
    setTab(t);
  };
  return (
    <>
      <div className="ops-hub-tabs" role="tablist" aria-label="运营看板">
        <div className="ops-seg">
          {LABELS.map(([t, label]) => (
            <button key={t} role="tab" aria-selected={tab === t} className={tab === t ? "on" : ""} onClick={() => go(t)}>{label}</button>
          ))}
        </div>
      </div>
      {tab === "metrics" ? <MetricsPage onOpenChat={onOpenChat} /> : tab === "issues" ? <IssuesPage /> : tab === "report" ? <ReportPage /> : tab === "repurchase" ? <OpsRepurchase /> : tab === "renewal" ? <RenewalPage /> : <OpsDashboard />}
    </>
  );
}
