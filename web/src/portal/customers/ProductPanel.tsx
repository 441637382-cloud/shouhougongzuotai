// 一家客户一个产品的环境资料：负责人和维保、各环境的版本 / License / 文档、产品备注和修改记录；能改的人点「编辑资料」
import { useCallback, useEffect, useState } from "react";
import CopyButton from "../../CopyButton";
import { fmtDateTime } from "../api";
import {
  SERVICE_LABEL,
  VERSION_KIND,
  VERSION_RESULT,
  customName,
  deleteProduct,
  envLabel,
  fetchRemarkHistory,
  fetchVersionHistory,
  instanceLabel,
  names,
  productShort,
  remarkDiff,
  safeURL,
  spreadLegacyDocs,
  versionSource,
  zeroTime,
  type BIVersion,
  type Instance,
  type InstanceDoc,
  type ProductSummary,
  type RemarkChange,
  type VersionEvent,
  type Workspace,
  fetchWorkspace,
} from "./api";
import { ImportLicenseDialog, LicenseDetails, LicenseLine } from "./License";
import ProductEdit, { type EditGuard } from "./ProductEdit";
import { listedInstances, matchesWorkspace, validRecords, verifyBinding, type EnvironmentLink } from "./environmentLink";

interface Props {
  guard: EditGuard;
  customerId: number;
  direct?: EnvironmentLink;
  customerName: string;
  product: string;
  notify: (t: string) => void;
  onChanged: () => void;
  onDeleted: () => void;
  /** 新登记的产品没保存就取消了 */
  onCancelNew: () => void;
}

/** 同一产品有多份档案时，必须由本人选择，不能按顺序或显示名猜测。 */
export default function ProductPanel({ records, ...props }: Props & { records: ProductSummary[] }) {
  const { customerId, customerName, product, direct } = props;
  const [picked, setPicked] = useState<EnvironmentLink>();
  const [multiple] = useState(records.length > 1);
  // 普通客户资料入口也要固定打开时的单档编号，不让列表刷新把编辑目标换成另一份。
  const [single] = useState<EnvironmentLink | undefined>(() => {
    if (direct || records.length !== 1 || records[0].workspace?.registered !== true) return;
    return { id: customerId, name: customerName, product, environmentId: records[0].id,
      instanceKey: listedInstances(records[0]) };
  });
  const ids = records.map(d => d.id).sort((a, b) => a - b);
  const expected = picked ?? direct ?? single;
  const choices = multiple || records.length > 1 || !!expected?.choices;
  const invalidRows = records.length > 0 && (!validRecords(records, customerId) || records.some(d => d.product_type !== product));
  const targetChanged = expected && (expected.name !== customerName || expected.id !== customerId ||
    JSON.stringify(expected.choices ?? [expected.environmentId]) !== JSON.stringify(ids));
  const registrationChanged = !choices && records.length === 1 && (
    records[0].workspace?.registered !== Boolean(expected) || (!expected && !!records[0].workspace?.instances?.length)
  );
  if (invalidRows || targetChanged || registrationChanged || (choices && !records.length)) {
    return <p className="tk-warn pad">档案清单已变化，请返回列表重新核对。</p>;
  }
  if (!choices) return <RecordPanel {...props} direct={expected} />;
  if (!picked) return (
    <div className="tk-d-scroll cu-record-list">
      <h4>选择环境档案</h4>
      <p className="muted">该产品有多份档案，请按编号和环境类型选择。选择后才能查看或编辑。</p>
      {records.map(d => {
        const types = [...new Set((d.workspace?.instances ?? []).filter(i => !i.archived).map(i => envLabel(i.environment_type)))];
        const registered = d.workspace?.registered === true;
        return (
          <button type="button" key={d.id} disabled={!registered}
            onClick={() => setPicked({ ...direct, id: customerId, name: customerName, product, environmentId: d.id,
              choices: ids, instanceKey: listedInstances(d) })}>
            <strong>档案 #{d.id}</strong>
            <span>{registered ? types.join("、") || "已登记" : "未登记环境"}</span>
            <small>{d.updated_at && `更新于 ${fmtDateTime(d.updated_at)}`}</small>
          </button>
        );
      })}
    </div>
  );
  return <RecordPanel {...props} key={picked.environmentId} direct={picked} reselect={() => setPicked(undefined)} />;
}

function RecordPanel({ customerId, customerName, product, direct, guard, reselect, notify, onChanged, onDeleted, onCancelNew }: Props & { reselect?: () => void }) {
  const [ws, setWs] = useState<Workspace | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [importing, setImporting] = useState<Instance | null>(null);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState<string | null>(null);

  const load = useCallback(
    async () => {
      try {
        if (direct?.choices) await verifyBinding(direct);
        const w = await fetchWorkspace(customerId, product, direct?.environmentId ?? undefined);
        if (!w?.revision || !Array.isArray(w.instances)) throw new Error("环境资料不完整，请刷新后再试");
        if (direct && !matchesWorkspace(direct, w)) {
          setWs(null);
          throw new Error("客户、产品或环境登记已变化，请返回会话重新核对");
        }
        if (direct?.source && !w.registered) await verifyBinding(direct);
        setWs(w);
        setError(null);
        if (!direct && !w.registered) setEditing(true);
      } catch (e) {
        setError(e instanceof Error ? e.message : "请稍后重试");
      }
    },
    [customerId, customerName, product, direct],
  );
  useEffect(() => {
    load();
  }, [load]);

  const switchRecord = reselect && <button className="tk-btn" onClick={reselect}>重选档案 #{direct?.environmentId}</button>;
  if (error)
    return (
      <div className="tk-d-scroll">
        <p className="tk-warn pt-err">
          环境资料加载失败：{error}
          {switchRecord}
          <button className="link" onClick={load}>
            重试
          </button>
        </p>
      </div>
    );
  if (!ws) return <p className="empty pad">加载中…</p>;

  if (editing)
    return (
      <ProductEdit
        ws={ws}
        guard={guard}
        direct={direct}
        onCancel={() => {
          if (!direct && !ws.registered) onCancelNew();
          else setEditing(false);
        }}
        onSaved={(saved) => {
          setWs(saved);
          setEditing(false);
          notify("环境资料已保存");
          onChanged();
        }}
      />
    );

  const platform = product === "数开平台";
  const canDelete = !!ws.can_delete && ws.customer_env_id > 0;
  const instances = spreadLegacyDocs(ws.instances, ws.env_address, ws.documents);
  const active = instances.filter((i) => !i.archived);
  const archived = instances.filter((i) => i.archived);
  const s = ws.service_product;
  const fromTask = (f: "tech_support" | "ops_support") => s?.[`${f}_source` as const] === "task";
  const person = (f: "tech_support" | "ops_support") => names(fromTask(f) ? s?.[f] : ws[f]);
  const gaps = [
    ...(!active.some((i) => i.documents.length) ? ["环境文档"] : []),
    ...(person("ops_support").length ? [] : ["运维负责人"]),
    ...(platform ? active.filter((i) => !i.current_version).map((i) => `${envLabel(i.environment_type)}的版本`) : []),
  ];

  return (
    <>
      <div className="tk-d-bar">
        {switchRecord}
        <button className="tk-btn primary" onClick={() => setEditing(true)}>
          编辑资料
        </button>
        <span className="muted cu-bar-note">
          {zeroTime(ws.updated_at) ? "" : `${fmtDateTime(ws.updated_at)} 更新`}
          {active.length > 0 && ` · ${active.length} 个环境`}
        </span>
        {canDelete && (
          <div className="tk-d-side">
            <button
              className="tk-btn pt-danger"
              disabled={busy}
              onClick={() => {
                if (!window.confirm(`删除「${customerName}」的${product}环境资料？环境、版本登记、文档都会一起删掉，旧系统里也没有了，不能恢复。`)) return;
                setBusy(true);
                setErr(null);
                deleteProduct(ws.customer_env_id)
                  .then(() => {
                    notify(`已删除${product}的环境资料`);
                    onDeleted();
                  })
                  .catch((e: Error) => setErr(e.message))
                  .finally(() => setBusy(false));
              }}
            >
              删除资料
            </button>
          </div>
        )}
      </div>
      <div className="tk-d-scroll">
        {err && <p className="tk-warn pt-err">{err}</p>}
        {gaps.length > 0 && (
          <p className="tk-warn">
            还缺：{gaps.join("、")}
            <button className="link" onClick={() => setEditing(true)}>
              去补上
            </button>
          </p>
        )}
        <dl className="tk-info cu-info">
          <dt>技术支持</dt>
          <dd>
            {person("tech_support").join("、") || <span className="muted">未登记</span>}
            {fromTask("tech_support") && <small className="muted cu-src">来自售后任务</small>}
          </dd>
          <dt>运维负责人</dt>
          <dd>
            {person("ops_support").join("、") || <span className="muted">未分配</span>}
            {fromTask("ops_support") && <small className="muted cu-src">来自售后任务</small>}
          </dd>
          <dt>部署负责人</dt>
          <dd>{names(ws.deploy_owner).join("、") || <span className="muted">未分配</span>}</dd>
          <dt>维保</dt>
          <dd>
            <span className={`tk-status cu-st-${s?.state || "unlinked"}`}>{SERVICE_LABEL[s?.state || "unlinked"] ?? s?.state}</span>
            {!!s?.source_task_count && <small className="muted cu-src">{s.service_count} 期服务</small>}
          </dd>
        </dl>

        <div className="tk-sec">
          <h4>
            环境
            <span className="muted">版本、License、文档按具体环境登记</span>
          </h4>
          {active.length === 0 && (
            <div className="cu-empty-env">
              <p className="muted">还没登记具体环境。</p>
              <ProductDocs docs={instances.length ? [] : spreadLegacyDocs([{ id: 0, environment_type: "", documents: [] }], ws.env_address, ws.documents)[0].documents} product={product} />
            </div>
          )}
          <div className="cu-envs">
            {active.map((i) => (
              <EnvCard
                key={i.client_key || i.id}
                i={i}
                ws={ws}
                platform={platform}
                onImport={ws.can_manage_licenses && i.id > 0 ? () => setImporting(i) : undefined}
              />
            ))}
          </div>
        </div>

        <div className="tk-sec">
          <h4>产品备注</h4>
          {ws.remark ? <div className="tk-body selectable">{ws.remark}</div> : <p className="muted cu-none">没有备注</p>}
          {ws.registered && <RemarkHistory customerId={customerId} product={product} revision={ws.revision} />}
        </div>

        {archived.length > 0 && (
          <div className="tk-sec">
            <h4>
              已归档的环境
              <span className="muted">不再出现在列表里，版本和授权记录还在</span>
            </h4>
            <ul className="cu-archived">
              {archived.map((i) => (
                <li key={i.client_key || i.id}>
                  <span>{instanceLabel(i)}</span>
                  {platform && <span className="cu-mono muted">{i.current_version || "版本未登记"}</span>}
                </li>
              ))}
            </ul>
          </div>
        )}

        {!zeroTime(ws.created_at) && (
          <p className="muted cu-foot">
            资料建于 {fmtDateTime(ws.created_at)}
            {!zeroTime(ws.updated_at) && `，最近维护 ${fmtDateTime(ws.updated_at)}`}
          </p>
        )}
      </div>
      {importing && (
        <ImportLicenseDialog
          customerId={customerId}
          product={product}
          instanceId={importing.id}
          environmentType={importing.environment_type}
          title={`${customerName} · ${product} · ${instanceLabel(importing)}`}
          onClose={() => setImporting(null)}
          onDone={() => {
            setImporting(null);
            notify("已导入 License，并设为这个环境在用的");
            load();
            onChanged();
          }}
        />
      )}
    </>
  );
}

/** 一个具体环境：类型、业务线、主环境，下面是版本、License、文档、备注 */
function EnvCard({ i, ws, platform, onImport }: { i: Instance & { documents: InstanceDoc[] }; ws: Workspace; platform: boolean; onImport?: () => void }) {
  const [openLic, setOpenLic] = useState(false);
  const [openVer, setOpenVer] = useState(false);
  const line = (i.business_line ?? "").trim();
  const custom = customName(i);
  const rec = i.license?.record;
  return (
    <div className="cu-env">
      <div className="cu-env-head">
        <b>{envLabel(i.environment_type)}</b>
        {[line, custom].filter(Boolean).length > 0 && <span className="muted">{[line, custom].filter(Boolean).join(" · ")}</span>}
        {i.is_primary && <span className="pt-tag">主环境</span>}
      </div>
      <dl className="cu-env-rows">
        <dt>{platform ? "ED 版本" : "BI 版本"}</dt>
        <dd>
          {platform ? (
            <>
              {i.current_version ? <span className="cu-mono cu-ver">{i.current_version}</span> : <span className="muted">版本未登记</span>}
              {i.current_version && !i.version_confirmed && <span className="cu-flag">待核实</span>}
              <small className="muted cu-src">
                {versionSource(i)}
                {i.version_source_at && !zeroTime(i.version_source_at) && ` · ${fmtDateTime(i.version_source_at).slice(0, 10)}`}
              </small>
              {i.id > 0 && (
                <button className="link cu-small" onClick={() => setOpenVer((v) => !v)}>
                  {openVer ? "收起记录" : "升级记录"}
                </button>
              )}
            </>
          ) : (
            <BIVersionView v={i.bi_version} />
          )}
        </dd>
        <dt>License</dt>
        <dd>
          <LicenseLine state={i.license} />
          {rec && (
            <button className="link cu-small" onClick={() => setOpenLic((v) => !v)}>
              {openLic ? "收起" : "详情"}
            </button>
          )}
          {onImport && (
            <button className="link cu-small" onClick={onImport}>
              导入 License
            </button>
          )}
        </dd>
        <dt>文档</dt>
        <dd>
          <DocLinks docs={i.documents} product={ws.product_type} />
        </dd>
        {i.memo && (
          <>
            <dt>备注</dt>
            <dd className="cu-memo">{i.memo}</dd>
          </>
        )}
      </dl>
      {openVer && <VersionHistory instanceId={i.id} />}
      {openLic && rec && <LicenseDetails record={rec} state={i.license} customerId={ws.customer_id} product={ws.product_type} instanceId={i.id} />}
    </div>
  );
}

function BIVersionView({ v }: { v?: BIVersion }) {
  const ok = v?.status === "confirmed" && !!v.version;
  return (
    <>
      {ok ? <span className="cu-mono cu-ver">{v!.version}</span> : <span className="muted">{v?.reason_code === "no_evidence" ? "暂无版本记录" : "版本待核实"}</span>}
      {(ok || v?.reason_code !== "no_evidence") && (
        <small className="muted cu-src">
          {ok ? `${v?.basis || "已确认版本"}${v?.source_at ? ` · ${fmtDateTime(v.source_at).slice(0, 10)}` : ""}` : v?.reason || "由 BI 运维任务同步"}
        </small>
      )}
      {v?.planned_version && (
        <small className="muted cu-src">
          计划升级到 <span className="cu-mono">{v.planned_version}</span>
          {v.planned_at && ` · ${fmtDateTime(v.planned_at).slice(0, 10)}`}
        </small>
      )}
    </>
  );
}

function DocLinks({ docs, product }: { docs: InstanceDoc[]; product: string }) {
  if (!docs.length) return <span className="muted">未登记</span>;
  return (
    <span className="cu-docs">
      {docs.map((d, n) => {
        const href = safeURL(d.url);
        const label = d.name || `${productShort(product)} 环境文档${docs.length > 1 ? ` ${n + 1}` : ""}`;
        return (
          <span key={d.url} className="cu-doc">
            {href ? (
              <a href={href} target="_blank" rel="noreferrer" title={href}>
                {label}
              </a>
            ) : (
              <span className="cu-warn-text" title={d.url}>
                {label}（地址要核实）
              </span>
            )}
            <CopyButton text={d.url} title="复制文档地址" />
          </span>
        );
      })}
    </span>
  );
}

/** 还没分到具体环境的产品级文档 */
function ProductDocs({ docs, product }: { docs: InstanceDoc[]; product: string }) {
  if (!docs.length) return null;
  return (
    <p className="cu-product-docs">
      <span className="muted">产品文档：</span>
      <DocLinks docs={docs} product={product} />
    </p>
  );
}

function VersionHistory({ instanceId }: { instanceId: number }) {
  const [items, setItems] = useState<VersionEvent[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    fetchVersionHistory(instanceId)
      .then((d) => setItems(d?.items ?? []))
      .catch((e: Error) => setError(e.message));
  }, [instanceId]);
  return (
    <div className="cu-sub">
      {error && <p className="error">{error}</p>}
      {!items && !error && <p className="muted">加载中…</p>}
      {items && items.length === 0 && <p className="muted">还没有版本变化记录</p>}
      {items && items.length > 0 && (
        <ol className="tk-log">
          {items.map((e) => (
            <li key={e.id} className={e.result === "success" ? "" : "bad"}>
              <time>{fmtDateTime(e.effective_at || e.recorded_at).slice(0, 10)}</time>
              <span>
                {VERSION_KIND[e.kind] ?? e.kind} <span className="cu-mono">{e.from_version || "未登记"}</span> → <span className="cu-mono">{e.to_version || "—"}</span>
                {e.result !== "success" && <span className="cu-warn-text">（{VERSION_RESULT[e.result] ?? e.result}）</span>}
                <span className="muted">
                  {" "}
                  · {e.operator}
                  {e.task_id > 0 && ` · 任务 #${e.task_id}`}
                  {e.note && ` · ${e.note}`}
                </span>
              </span>
            </li>
          ))}
        </ol>
      )}
    </div>
  );
}

/** 产品备注的修改记录：谁、什么时候、改了哪几行 */
function RemarkHistory({ customerId, product, revision }: { customerId: number; product: string; revision: string }) {
  const [open, setOpen] = useState(false);
  const [page, setPage] = useState(1);
  const [data, setData] = useState<{ items: RemarkChange[]; total: number } | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    if (!open) return;
    setError(null);
    fetchRemarkHistory(customerId, product, page)
      .then((d) => setData({ items: d?.items ?? [], total: d?.total ?? 0 }))
      .catch((e: Error) => setError(e.message));
  }, [open, customerId, product, page, revision]);
  return (
    <div className="cu-remark-hist">
      <button className="link cu-small" onClick={() => setOpen((v) => !v)}>
        {open ? "收起修改记录" : "看修改记录"}
      </button>
      {open && (
        <div className="cu-sub">
          {error && <p className="error">{error}</p>}
          {!data && !error && <p className="muted">加载中…</p>}
          {data && data.items.length === 0 && <p className="muted">还没有修改记录</p>}
          {data?.items.map((c) => (
            <div key={c.id} className="cu-diff">
              <p className="muted">
                {fmtDateTime(c.recorded_at)} · {c.operator_name || "有人"}
              </p>
              <pre>
                {remarkDiff(c.before, c.after).map((l, n) => (
                  <span key={n} className={`cu-diff-${l.kind}`}>
                    {l.kind === "added" ? "+ " : l.kind === "removed" ? "− " : "  "}
                    {l.text || " "}
                    {"\n"}
                  </span>
                ))}
              </pre>
            </div>
          ))}
          {data && data.total > 10 && (
            <div className="cu-pager">
              <button className="tk-btn" disabled={page <= 1} onClick={() => setPage(page - 1)}>
                上一页
              </button>
              <span className="muted">
                {page} / {Math.ceil(data.total / 10)}
              </span>
              <button className="tk-btn" disabled={page * 10 >= data.total} onClick={() => setPage(page + 1)}>
                下一页
              </button>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
