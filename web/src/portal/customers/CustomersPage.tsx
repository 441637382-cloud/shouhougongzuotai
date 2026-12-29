// 客户资料：左边是客户列表（按产品、快捷视图、维保和 License 状态筛），右边是一家客户的环境资料、项目、基本信息。
// 数据、校验、权限都在旧运维门户，这里以本人身份读写，和在旧系统「客户环境信息」里操作一样。
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useVisibleInterval } from "../../visible";
import { fetchPortalMe, type PortalUser } from "../api";
import PortalGate from "../PortalGate";
import {
  ENV_TYPES,
  LICENSE_FILTERS,
  QUICK_VIEWS,
  SERVICE_FILTERS,
  isCustomerAdmin,
  licenseStatus,
  listCustomers,
  normProduct,
  owners,
  rowProducts,
  type CustomerRow,
  type ListFilters,
} from "./api";
import CustomerDetail from "./CustomerDetail";
import type { EditGuard } from "./ProductEdit";
import { environmentRow, listedInstances, type EnvironmentLink } from "./environmentLink";
import { fetchUpgradeAccess } from "../../upgrades/api";
import { TagDialog } from "./CustomerInfo";
import "../../tickets/tickets.css";
import "../portal.css";
import "./customers.css";

const PAGE = 50;
const PRODUCT_TABS: [string, string][] = [
  ["", "全部产品"],
  ["数开平台", "数开平台"],
  ["有数BI", "有数BI"],
];

interface Props {
  notify: (text: string) => void;
  environment?: EnvironmentLink;
}

export default function CustomersPage({ notify, environment }: Props) {
  const [me, setMe] = useState<PortalUser | null>(null);
  const [gateError, setGateError] = useState<string | null>(null);
  const loadMe = useCallback(() => {
    setGateError(null);
    fetchPortalMe(true)
      .then(setMe)
      .catch((e: Error) => setGateError(e.message));
  }, []);
  useEffect(loadMe, [loadMe]);
  if (!me) return <PortalGate what="客户资料" oldPath="/customers/envs" error={gateError} onRetry={loadMe} />;
  return <Customers me={me} notify={notify} environment={environment} />;
}

/** 别的页面（如目标看板）带着客户名、产品打开：#customers?customer_name=…&product_type=…
 *  按名字找到这家客户选中，右边打开这个产品的资料；列表不按产品、环境类型筛，免得这家客户被筛掉 */
function linkedCustomer() {
  if (!location.hash.startsWith("#customers?")) return null;
  const p = new URLSearchParams(location.hash.slice("#customers?".length));
  const product = p.get("product_type") || "";
  return { name: (p.get("customer_name") || "").trim(), product: PRODUCT_TABS.some(([k]) => k === product) ? product : "" };
}

function Customers({ me, notify, environment }: Props & { me: PortalUser }) {
  const admin = isCustomerAdmin(me);
  const [linked] = useState(() => environment ?? linkedCustomer());
  const [product, setProduct] = useState("");
  const [quick, setQuick] = useState("");
  const [q, setQ] = useState(linked?.name ?? "");
  const [more, setMore] = useState(false);
  const [service, setService] = useState("");
  const [license, setLicense] = useState("");
  const [envType, setEnvType] = useState("");
  // 带着客户名打开的：第一次取到列表时选中这家客户，地址换回 #customers
  const pickName = useRef(linked?.name ?? "");
  useEffect(() => {
    if (linked) history.replaceState(null, "", "#customers");
  }, [linked]);
  const [items, setItems] = useState<CustomerRow[] | null>(null);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [error, setError] = useState<string | null>(null);
  const [selected, setSelected] = useState<CustomerRow | null>(null);
  const [direct, setDirect] = useState<EnvironmentLink>();
  const guard = useRef<EditGuard["current"]>(null);
  const canLeave = () => {
    if (guard.current === "busy") {
      notify("正在保存或合并环境资料，请稍后再切换");
      return false;
    }
    return !guard.current || window.confirm("环境资料有未保存的修改。放弃修改并切换？");
  };
  // BI 组、BI 运维组（和管理员）能在客户详情里直接给这家客户提升级（会话没接进工作台的客户也能提）
  const [canUpgrade, setCanUpgrade] = useState(false);
  useEffect(() => {
    fetchUpgradeAccess()
      .then((a) => setCanUpgrade(a.allowed))
      .catch(() => setCanUpgrade(false));
  }, []);
  const [creating, setCreating] = useState(false);

  const filters: ListFilters = {
    customer_name: q.trim(),
    product_type: product,
    quick_view: quick,
    service_status: service,
    license_status: license,
    environment_type: envType,
  };
  const key = JSON.stringify(filters);
  const moreCount = [service, license, envType].filter(Boolean).length;

  const load = useCallback(
    (nextPage = 1) =>
      listCustomers(JSON.parse(key) as ListFilters, nextPage, PAGE)
        .then((d) => {
          const rows = (d?.items ?? []).map((r) => ({ ...r, details: (r.details ?? []).map((x) => ({ ...x, product_type: normProduct(x.product_type) })) }));
          setItems((prev) => (nextPage > 1 && prev ? [...prev, ...rows] : rows));
          setTotal(d?.total ?? 0);
          setPage(nextPage);
          setError(null);
          // 右边开着的客户跟着刷新（负责人、维保状态可能变了）
          let linkedRow: CustomerRow | undefined;
          if (pickName.current && environment) {
            const exact = environmentRow(rows, d.total, environment.name, environment.product, true);
            if (exact?.row.customer_id === environment.id && exact.environmentId === environment.environmentId &&
                JSON.stringify(exact.choices) === JSON.stringify(environment.choices)) {
              linkedRow = exact.row;
              setDirect({ ...environment, instanceKey: listedInstances(exact.row.details?.find(d => d.id === environment.environmentId)) });
            } else notify("客户或产品信息已变化，未自动打开环境");
          } else if (pickName.current) {
            const same = rows.filter(r => r.customer_name.trim() === pickName.current);
            if (same.length === 1 && rows.length === d.total) linkedRow = same[0];
          }
          pickName.current = "";
          if (!guard.current) {
            setSelected((cur) => linkedRow ?? (cur ? (rows.find((r) => r.customer_id === cur.customer_id) ?? cur) : cur));
          }
        })
        .catch((e: Error) => setError(e.message)),
    [key, environment, notify],
  );

  // 改筛选时重新取；搜客户名等打完字
  const first = useRef(true);
  const initialEnvironmentKey = useRef(environment ? key : null);
  useEffect(() => {
    setItems(null);
    // 档案直达的第一次加载由下方可见轮询立即执行，避免两个响应争用同一跳转。
    if (initialEnvironmentKey.current === key) {
      first.current = false;
      return;
    }
    if (environment) {
      initialEnvironmentKey.current = null;
      pickName.current = "";
    }
    const t = setTimeout(() => load(1), first.current ? 0 : 300);
    first.current = false;
    return () => clearTimeout(t);
  }, [load, environment]);

  // 别人改了资料、任务那边换了负责人也要看得到：页面开着时一分钟刷新一次（翻过页的不动，免得列表跳）
  const latest = useRef({ load, page });
  latest.current = { load, page };
  useVisibleInterval(() => {
    if (latest.current.page === 1) latest.current.load(1);
  }, 60_000);

  const today = Date.now();
  const emptyText = q || quick || product || moreCount ? "没有符合条件的客户" : "旧系统里还没有客户";

  return (
    <div className={`tk-layout pt-layout ${selected ? "has-target" : ""}`}>
      <div className="tk-list">
        <div className="tabs group-tabs">
          {PRODUCT_TABS.map(([k, label]) => (
            <button key={k} className={product === k ? "on" : ""} onClick={() => setProduct(k)}>
              {label}
            </button>
          ))}
        </div>
        <div className="tk-list-tools">
          <input className="group-search" placeholder="搜客户名称" value={q} onChange={(e) => setQ(e.target.value)} />
          <button className={`tk-btn ${more || moreCount ? "cu-more-on" : ""}`} onClick={() => setMore((v) => !v)} aria-expanded={more}>
            筛选{moreCount > 0 && <span className="tab-count">{moreCount}</span>}
          </button>
          {admin && (
            <button className="tk-btn primary" onClick={() => setCreating(true)}>
              新建客户
            </button>
          )}
        </div>
        {more && (
          <div className="cu-filters">
            <select value={service} onChange={(e) => setService(e.target.value)} aria-label="维保状态">
              <option value="">维保状态</option>
              {SERVICE_FILTERS.map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
            <select value={license} onChange={(e) => setLicense(e.target.value)} aria-label="License 状态">
              <option value="">License</option>
              {LICENSE_FILTERS.map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
            <select value={envType} onChange={(e) => setEnvType(e.target.value)} aria-label="环境类型">
              <option value="">环境类型</option>
              {ENV_TYPES.map(([k, v]) => (
                <option key={k} value={k}>
                  {v}
                </option>
              ))}
            </select>
            {moreCount > 0 && (
              <button
                className="link"
                onClick={() => {
                  setService("");
                  setLicense("");
                  setEnvType("");
                }}
              >
                清空
              </button>
            )}
          </div>
        )}
        <div className="tk-state">
          {QUICK_VIEWS.map(([k, label]) => (
            <button key={k} className={quick === k ? "on" : ""} onClick={() => setQuick(k)}>
              {label}
            </button>
          ))}
          {items && <span className="muted">{total} 家</span>}
        </div>
        {error && (
          <p className="error pad">
            加载失败：{error}
            <button className="link" onClick={() => load(1)}>
              重试
            </button>
          </p>
        )}
        {!items && !error && <p className="empty pad">加载中…</p>}
        {items && items.length === 0 && <p className="empty pad">{emptyText}</p>}
        <ul>
          {(items ?? []).map((r) => (
            <Item key={r.customer_id} r={r} me={me} now={today} productFilter={product} on={selected?.customer_id === r.customer_id}
              onClick={() => {
                if (selected?.customer_id === r.customer_id || !canLeave()) return;
                setDirect(undefined);
                setSelected(r);
              }} />
          ))}
          {items && items.length < total && (
            <li className="pt-more-li">
              <button className="tk-btn" onClick={() => load(page + 1)}>
                再加载 {Math.min(PAGE, total - items.length)} 家（共 {total} 家）
              </button>
            </li>
          )}
        </ul>
      </div>
      <section className="tk-detail">
        {!selected && (
          <div className="empty pad tk-empty">
            <p>在左边选一家客户，看环境、版本、License、文档和负责人。</p>
            <p className="muted">资料记在旧运维门户里，在这里改和在旧系统里改是一样的。</p>
          </div>
        )}
        {selected && (
          <CustomerDetail
            key={selected.customer_id}
            row={selected}
            guard={guard}
            canLeave={canLeave}
            direct={direct}
            me={me}
            canUpgrade={canUpgrade}
            initialProduct={product || (linked && selected.customer_name === linked.name ? linked.product : "")}
            notify={notify}
            onBack={() => setSelected(null)}
            onChanged={() => load(1)}
            onRemoved={() => {
              setSelected(null);
              load(1);
            }}
          />
        )}
      </section>
      {creating && (
        <TagDialog
          tag={null}
          onClose={() => setCreating(false)}
          onSaved={(name) => {
            setCreating(false);
            notify(`已新建客户「${name}」`);
            setQ(name);
          }}
        />
      )}
    </div>
  );
}

/** 列表里的一家客户：名称和维保状态，下面是各产品的环境数，再下面是要处理的事和负责人 */
function Item({ r, me, now, productFilter, on, onClick }: { r: CustomerRow; me: PortalUser; now: number; productFilter: string; on: boolean; onClick: () => void }) {
  const products = rowProducts(r).filter((p) => !productFilter || p === productFilter);
  const details = r.details ?? [];
  const services = r.service_products ?? [];
  const state = (() => {
    const xs = services.filter((s) => products.includes(s.product_type)).map((s) => s.state);
    for (const s of ["in_progress", "published", "unknown", "completed"]) if (xs.includes(s)) return s;
    return details.length ? "unlinked" : "none";
  })();
  let expired = 0;
  let expiring = 0;
  let missing = 0;
  let pending = 0;
  const me_ = me.name.trim();
  let mine = false;
  const techs = new Set<string>();
  const parts = products.map((p) => {
    const records = details.filter((x) => x.product_type === p);
    const s = services.find((x) => x.product_type === p);
    for (const record of records.length ? records : [undefined]) {
      const o = owners(record, s);
      o.tech.forEach((n) => techs.add(n));
      if ([...o.tech, ...o.ops, ...o.deploy].includes(me_)) mine = true;
    }
    if (!records.length) return `${p} 未建档`;
    const live = records.flatMap(d => d.workspace?.instances ?? []).filter(i => !i.archived);
    missing += records.reduce((n, d) => n + (d.workspace?.missing_items ?? []).length, 0)
      + live.reduce((n, i) => n + i.missing_items.length, 0);
    for (const i of live) {
      if (p === "数开平台" && i.version && i.version_status === "pending") pending++;
      const rec = i.license?.record;
      if (!rec) continue;
      const st = licenseStatus(rec, now);
      if (st === "expired") expired++;
      else if (st === "expiring") expiring++;
    }
    if (records.length > 1) return `${p} ${records.length} 份档案 · ${live.length} 个环境`;
    return live.length ? `${p} ${live.length} 个环境` : `${p} 没登记环境`;
  });
  return (
    <li className={on ? "on" : ""} onClick={onClick}>
      <div className="tk-li-top">
        <span className="tk-li-cust">{r.customer_name}</span>
        {state === "none" ? (
          <span className="tk-status cu-st-none">未建档</span>
        ) : (
          <span className={`tk-status cu-st-${state}`}>{state === "unlinked" ? "未关联服务" : { in_progress: "维保中", published: "待认领", unknown: "待核实", completed: "维保结束" }[state]}</span>
        )}
      </div>
      <div className="tk-li-title pt-li-sub">{parts.join(" · ") || <span className="muted">还没有产品资料</span>}</div>
      <div className="tk-li-bottom">
        {expired > 0 && <span className="cu-flag bad">License 已到期</span>}
        {!expired && expiring > 0 && <span className="cu-flag warn">License 快到期</span>}
        {missing > 0 && <span className="cu-flag warn">待补 {missing} 项</span>}
        {pending > 0 && <span className="cu-flag">版本待核实</span>}
        <span className="tk-li-who">{mine ? "我负责" : [...techs].slice(0, 2).join("、")}</span>
      </div>
    </li>
  );
}
