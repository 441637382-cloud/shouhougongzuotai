// 一家客户：上面是名称和分组，下面按页签看各产品的环境资料、项目、客户信息
import { useEffect, useState } from "react";
import type { PortalUser } from "../api";
import { PRODUCTS, SERVICE_LABEL, fetchProjects, fetchTags, rowProducts, type CustomerRow, type CustomerTag, type ProjectRelation } from "./api";
import CustomerInfo from "./CustomerInfo";
import ProductPanel from "./ProductPanel";
import type { EditGuard } from "./ProductEdit";
import type { EnvironmentLink } from "./environmentLink";
import Projects from "./Projects";
import UpgradeDialog, { upgradeCount } from "../../upgrades/UpgradeDialog";

interface Props {
  guard: EditGuard;
  canLeave: () => boolean;
  row: CustomerRow;
  direct?: EnvironmentLink;
  me: PortalUser;
  /** 能提升级（BI 组、BI 运维组、管理员）：标题旁放「提交升级」 */
  canUpgrade?: boolean;
  /** 列表按产品筛着的，先打开那个产品 */
  initialProduct: string;
  notify: (t: string) => void;
  onBack: () => void;
  /** 资料改了，刷新列表 */
  onChanged: () => void;
  /** 客户被删了 */
  onRemoved: () => void;
}

export default function CustomerDetail({ row, me, canUpgrade, initialProduct, direct, guard, canLeave, notify, onBack, onChanged, onRemoved }: Props) {
  const [upgrading, setUpgrading] = useState(false);
  const products = rowProducts(row);
  // 刚登记、还没保存的产品也要有页签
  const [extra, setExtra] = useState<string[]>([]);
  const tabsProducts = [...products, ...extra.filter((p) => !products.includes(p))];
  const [tab, setTab] = useState(() => (initialProduct && products.includes(initialProduct) ? initialProduct : (products[0] ?? "info")));
  const [tag, setTag] = useState<CustomerTag | null | undefined>(undefined);
  const [projects, setProjects] = useState<ProjectRelation[] | null>(null);
  const [projectsError, setProjectsError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const switchTab = (next: string) => {
    if (next !== tab && canLeave()) setTab(next);
  };
  const addable = PRODUCTS.filter((p) => !tabsProducts.includes(p));

  const loadTag = (fresh = false) =>
    fetchTags(fresh)
      .then((ts) => setTag(ts.find((t) => t.id === row.customer_id) ?? ts.find((t) => t.name === row.customer_name) ?? null))
      .catch(() => setTag(null));
  const loadProjects = () =>
    fetchProjects(row.customer_name)
      .then((d) => {
        setProjects(d?.items ?? []);
        setProjectsError(null);
      })
      .catch((e: Error) => setProjectsError(e.message));
  useEffect(() => {
    loadTag();
    loadProjects();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [row.customer_id]);

  const services = row.service_products ?? [];
  const live = services.filter((s) => s.state === "in_progress").map((s) => s.product_type);

  return (
    <div className="tk-d">
      <div className="tk-d-head">
        <button className="link back" onClick={() => canLeave() && onBack()}>
          ‹ 返回
        </button>
        <div className="tk-d-title">
          <h3>{row.customer_name}</h3>
          {canUpgrade && (
            <button type="button" className="tk-btn cu-upgrade" title="给这家客户提有数BI 升级，发给 BI 运维审批排期（会话没接进工作台也能提）" onClick={() => setUpgrading(true)}>
              提交升级
            </button>
          )}
        </div>
        <div className="tk-d-meta">
          {tag?.group && <span className="pt-tag">{tag.group}</span>}
          {live.length > 0 ? (
            <span className="tk-status cu-st-in_progress">{live.join("、")} 维保中</span>
          ) : services.length > 0 ? (
            <span className="tk-status cu-st-completed">{services.map((s) => `${s.product_type} ${SERVICE_LABEL[s.state] ?? s.state}`).join("、")}</span>
          ) : null}
          {projects && projects.length > 0 && <span>{projects.length} 个项目</span>}
          {tag?.description && <span className="muted cu-desc">{tag.description}</span>}
        </div>
        <div className="cu-tabs" role="tablist">
          {tabsProducts.map((p) => (
            <button key={p} role="tab" aria-selected={tab === p} className={tab === p ? "on" : ""} onClick={() => switchTab(p)}>
              {p}
            </button>
          ))}
          <button role="tab" aria-selected={tab === "projects"} className={tab === "projects" ? "on" : ""} onClick={() => switchTab("projects")}>
            项目{projects && projects.length > 0 && <span className="cu-n">{projects.length}</span>}
          </button>
          <button role="tab" aria-selected={tab === "info"} className={tab === "info" ? "on" : ""} onClick={() => switchTab("info")}>
            客户信息
          </button>
          {addable.length > 0 && (
            <span className="pt-anchor cu-add">
              <button className="link" onClick={() => setAdding((v) => !v)} aria-expanded={adding}>
                ＋ 登记产品
              </button>
              {adding && (
                <span className="cu-add-menu" role="menu">
                  {addable.map((p) => (
                    <button
                      key={p}
                      role="menuitem"
                      onClick={() => {
                        setAdding(false);
                        if (!canLeave()) return;
                        setExtra((xs) => [...xs, p]);
                        setTab(p);
                      }}
                    >
                      {p}
                    </button>
                  ))}
                </span>
              )}
            </span>
          )}
        </div>
      </div>
      {tabsProducts.includes(tab) && (
        <ProductPanel
          key={tab}
          guard={guard}
          customerId={row.customer_id}
          customerName={row.customer_name}
          product={tab}
          records={(row.details ?? []).filter(d => d.product_type === tab)}
          direct={direct?.product === tab ? direct : undefined}
          notify={notify}
          onChanged={onChanged}
          onDeleted={() => {
            setExtra((xs) => xs.filter((p) => p !== tab));
            setTab("info");
            onChanged();
          }}
          onCancelNew={() => {
            setExtra((xs) => xs.filter((p) => p !== tab));
            setTab(products[0] ?? "info");
          }}
        />
      )}
      {tab === "projects" && (
        <Projects customerName={row.customer_name} me={me} items={projects} error={projectsError} onReload={loadProjects} notify={notify} />
      )}
      {upgrading && (
        <UpgradeDialog
          seed={{ customer_name: row.customer_name }}
          onClose={() => setUpgrading(false)}
          onDone={(u, all) => {
            setUpgrading(false);
            notify(`${upgradeCount(all)}已提交给${u.approver_name ?? " BI 运维"}审批，进度在「BI运维任务 → 升级申请」里看`);
          }}
        />
      )}
      {tab === "info" && (
        <CustomerInfo
          row={row}
          tag={tag}
          me={me}
          notify={notify}
          onSaved={() => {
            loadTag(true);
            onChanged();
          }}
          onRemoved={onRemoved}
        />
      )}
    </div>
  );
}
