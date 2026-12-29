// 编辑一家客户一个产品的环境资料：整份提交给旧系统（带版本号防覆盖），规则照旧系统：
// 来自售后任务的负责人不能在这里改；登记过版本的数开环境只能归档不能删、版本不能改回未登记；
// 新选的 License 要勾确认在用；版本只有运维和管理员能登记，License 只有运维、实施、技术支持、BI 组和管理员能登记。
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { PortalError } from "../api";
import { matchesWorkspace, verifyBinding, type EnvironmentLink } from "./environmentLink";
import { PeoplePicker } from "../tasks/TaskDetail";
import {
  ENV_TYPES,
  cleanDocs,
  cleanName,
  envLabel,
  fetchEDVersions,
  fetchWorkspace,
  instanceLabel,
  names,
  newKey,
  productDocs,
  rollupDocs,
  safeURL,
  saveWorkspace,
  spreadLegacyDocs,
  type EDVersion,
  type Instance,
  type InstanceDoc,
  type LicenseRecord,
  type Workspace,
} from "./api";
import { LicenseLine, LicensePicker } from "./License";

type DraftInst = Instance & {
  documents: InstanceDoc[];
  remove?: boolean;
  confirm_version?: boolean;
  license_selection?: { record_id: number; confirmed: boolean };
  license_draft?: LicenseRecord;
};
interface Draft {
  tech_support: string;
  ops_support: string;
  deploy_owner: string;
  remark: string;
  /** 还没有具体环境时的产品级文档 */
  documents: InstanceDoc[];
  instances: DraftInst[];
}
type PersonField = "tech_support" | "ops_support" | "deploy_owner";

function toDraft(ws: Workspace): Draft {
  return {
    tech_support: ws.tech_support || "",
    ops_support: ws.ops_support || "",
    deploy_owner: ws.deploy_owner || "",
    remark: ws.remark || "",
    documents: cleanDocs(productDocs(ws.env_address, ws.documents)),
    instances: spreadLegacyDocs(ws.instances, ws.env_address, ws.documents).map((i, n) => ({
      ...i,
      client_key: i.client_key || `saved-${i.id || n}`,
      business_line: i.business_line || "",
      current_version: i.current_version || "",
      current_version_id: i.current_version_id || 0,
      memo: i.memo || "",
      archived: !!i.archived,
      // 名称只留有区别的部分；和类型一样时就用类型名
      name: cleanName(i.name) || envLabel(i.environment_type),
      confirm_version: false,
    })),
  };
}

function newInstance(type: string, same: number, docs: InstanceDoc[] = []): DraftInst {
  return {
    id: 0,
    client_key: newKey(),
    environment_type: type,
    name: same ? `${envLabel(type)} ${same + 1}` : envLabel(type),
    business_line: "",
    is_primary: false,
    current_version: "",
    current_version_id: 0,
    memo: "",
    documents: docs,
    archived: false,
  };
}

const sameDocs = (a?: InstanceDoc[], b?: InstanceDoc[]) => JSON.stringify(cleanDocs(a)) === JSON.stringify(cleanDocs(b));

export type EditGuard = { current: "dirty" | "busy" | null };

interface Props {
  guard: EditGuard;
  ws: Workspace;
  direct?: EnvironmentLink;
  onCancel: () => void;
  onSaved: (ws: Workspace) => void;
}

export default function ProductEdit({ ws: initial, direct, guard, onCancel, onSaved }: Props) {
  const [base, setBase] = useState(initial); // 这次编辑基于的那一版
  const [draft, setDraft] = useState<Draft>(() => {
    const d = toDraft(initial);
    if (!direct && !initial.registered) {
      // 还没建档的先放一个生产环境，省一步；默认那几个环境里把第一个生产环境当主环境
      if (!d.instances.length) d.instances = [{ ...newInstance("PROD", 0, d.documents), is_primary: true }];
      else if (!d.instances.some((i) => i.is_primary)) {
        const k = (d.instances.find((i) => i.environment_type === "PROD") ?? d.instances[0]).client_key;
        d.instances = d.instances.map((i) => (i.client_key === k ? { ...i, is_primary: true } : i));
      }
    }
    return d;
  });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [conflict, setConflict] = useState(false);
  const [merging, setMerging] = useState(false);
  const originalDraft = useRef(draft);
  const dirty = originalDraft.current !== draft;
  useLayoutEffect(() => {
    guard.current = saving || merging ? "busy" : dirty ? "dirty" : null;
    return () => { guard.current = null; };
  }, [guard, dirty, saving, merging]);
  const [versions, setVersions] = useState<EDVersion[] | null>(null);
  const [versionsError, setVersionsError] = useState<string | null>(null);
  const requestKey = useRef("");
  const top = useRef<HTMLDivElement>(null);

  const platform = base.product_type === "数开平台";
  const canVersion = platform && base.can_manage_versions;
  const canLicense = !!base.can_manage_licenses;
  const canDelete = !!base.can_delete;
  const s = base.service_product;
  const fromTask = (f: PersonField) => f !== "deploy_owner" && s?.[`${f}_source` as "tech_support_source"] === "task";

  useEffect(() => {
    if (!canVersion) return;
    fetchEDVersions(base.customer_id)
      .then(setVersions)
      .catch((e: Error) => setVersionsError(e.message));
  }, [canVersion, base.customer_id]);

  const change = (patch: Partial<Draft>) => {
    requestKey.current = "";
    setDraft((d) => ({ ...d, ...patch }));
  };
  const updateInst = (key: string, patch: Partial<DraftInst>) => {
    requestKey.current = "";
    setDraft((d) => ({
      ...d,
      instances: d.instances.map((i) =>
        i.client_key === key
          ? { ...i, ...patch, ...(patch.current_version !== undefined && patch.current_version !== i.current_version ? { confirm_version: false } : {}) }
          : patch.is_primary
            ? { ...i, is_primary: false }
            : i,
      ),
    }));
  };
  const original = (i: DraftInst) => base.instances.find((o) => o.client_key === i.client_key || (i.id > 0 && o.id === i.id));

  const active = draft.instances.filter((i) => !i.archived && !i.remove);
  const archived = draft.instances.filter((i) => i.archived && !i.remove);
  const removed = draft.instances.filter((i) => i.remove);
  const lineOptions = useMemo(
    () => [...new Set([...(base.business_line_options ?? []), ...draft.instances.map((i) => (i.business_line ?? "").trim())])].filter(Boolean),
    [base.business_line_options, draft.instances],
  );

  // 已保存的数开环境只能归档（版本台账还在引用）；有删除权限的才能删有数BI 的环境；没保存的随时能移除
  const removal = (i: DraftInst): "archive" | "remove" | null => (i.id <= 0 ? "remove" : platform ? (canVersion ? "archive" : null) : canDelete ? "remove" : null);

  const addEnv = () => {
    const type = platform ? "SIM" : active.some((i) => i.environment_type === "PROD") ? "TEST" : "PROD";
    const docs = !active.length ? draft.documents : [];
    change({ instances: [...draft.instances, newInstance(type, draft.instances.filter((i) => i.environment_type === type).length, docs)] });
  };

  const fail = (msg: string) => {
    setError(msg);
    top.current?.scrollIntoView({ block: "start", behavior: "smooth" });
  };

  const activeForm = useRef(true);
  useLayoutEffect(() => {
    activeForm.current = true;
    return () => { activeForm.current = false; };
  }, []);
  const save = async () => {
    if (saving || conflict) return;
    const badDoc = (docs: InstanceDoc[]) => docs.some((d) => (d.url.trim() || d.name.trim()) && !safeURL(d.url));
    if (active.some((i) => badDoc(i.documents)) || (!active.length && badDoc(draft.documents)))
      return fail("每份文档请填以 http:// 或 https:// 开头的完整链接");
    if (platform && active.some((i) => !i.current_version && original(i)?.id && original(i)?.current_version))
      return fail("已经登记过版本的环境不能改回「版本未登记」，请选对版本号");
    if (active.some((i) => i.license_selection?.record_id && !i.license_selection.confirmed))
      return fail("新选的 License 请勾上「已核对，这是当前在用的」；不确定就选「暂不登记」");
    if (active.some((i) => !i.name.trim())) return fail("请填写环境名称");
    setSaving(true);
    setError(null);
    if (direct?.source) {
      try {
        await verifyBinding(direct);
      } catch {
        setSaving(false);
        return fail("无法确认当前客户关联，请返回会话核对。未提交修改。");
      }
      if (!activeForm.current) return;
    }
    if (!requestKey.current) requestKey.current = newKey();
    const instances = draft.instances
      .filter((i) => i.id > 0 || !i.remove)
      .map((i) => ({
        id: i.id,
        client_key: i.client_key,
        environment_type: i.environment_type,
        name: i.name.trim(),
        business_line: (i.business_line ?? "").trim(),
        is_primary: i.is_primary,
        current_version_id: i.current_version_id || 0,
        current_version: i.current_version || "",
        memo: i.memo || "",
        documents: cleanDocs(i.documents),
        archived: i.archived,
        confirm_version: !!i.confirm_version,
        ...(i.remove ? { remove: true } : {}),
        ...(i.license_selection !== undefined ? { license_selection: i.license_selection } : {}),
      }));
    const rolled = rollupDocs(instances, draft.documents);
    saveWorkspace({
      customer_id: base.customer_id,
      customer_env_id: base.customer_env_id,
      product_type: base.product_type,
      revision: base.revision,
      request_key: requestKey.current,
      env_address: rolled.env_address,
      documents: rolled.documents,
      tech_support: draft.tech_support.trim(),
      ops_support: draft.ops_support.trim(),
      deploy_owner: draft.deploy_owner.trim(),
      remark: draft.remark,
      instances,
    })
      .then((saved) => {
        if (direct && !matchesWorkspace(direct, saved)) {
          fail("保存结果与所选档案不一致，请返回核对，勿重复提交");
          return;
        }
        onSaved(saved);
      })
      .catch((e: Error) => {
        const is409 = e instanceof PortalError && e.status === 409;
        setConflict(is409);
        fail(is409 ? "资料刚被别人改过。你填的都还在，点「合进最新资料」把别人的修改合进来，再保存。" : `保存失败，你填的都还在：${e.message}`);
      })
      .finally(() => setSaving(false));
  };

  // 别人先保存了：拿最新的一版，你改过的地方保留，没动的跟着最新的走（和旧系统一样的合法）
  const mergeLatest = async () => {
    if (saving || merging) return;
    setMerging(true);
    if (direct?.source) {
      try {
        await verifyBinding(direct);
      } catch {
        setMerging(false);
        return fail("无法确认当前客户关联，请返回会话核对。未读取最新资料，已保留你的修改。");
      }
      if (!activeForm.current) return;
    }
    fetchWorkspace(base.customer_id, base.product_type, base.customer_env_id || undefined)
      .then((latest) => {
        if (!activeForm.current) return;
        if (!latest?.revision || !Array.isArray(latest.instances) ||
            (direct && !matchesWorkspace(direct, latest))) throw new Error("所选档案已变化，请重新核对");
        const old = toDraft(base);
        const merged = toDraft(latest);
        for (const f of ["tech_support", "ops_support", "deploy_owner", "remark"] as const) if (draft[f] !== old[f]) merged[f] = draft[f];
        if (!sameDocs(draft.documents, old.documents)) merged.documents = draft.documents;
        const matched = new Set<DraftInst>();
        const kept: DraftInst[] = [];
        for (const mine of draft.instances) {
          const was = old.instances.find((i) => i.client_key === mine.client_key || (mine.id > 0 && i.id === mine.id));
          if (!was) {
            kept.push(mine);
            continue;
          }
          const cur = merged.instances.find((i) => (mine.id > 0 && i.id === mine.id) || i.client_key === mine.client_key);
          if (!cur) continue; // 别人删掉了
          matched.add(cur);
          const item: DraftInst = { ...cur };
          for (const f of ["environment_type", "business_line", "name", "is_primary", "memo", "archived", "remove"] as const)
            if (mine[f] !== was[f]) Object.assign(item, { [f]: mine[f] });
          if (mine.current_version !== was.current_version || mine.current_version_id !== was.current_version_id) {
            item.current_version = mine.current_version;
            item.current_version_id = mine.current_version_id;
          }
          if (!sameDocs(mine.documents, was.documents)) item.documents = mine.documents;
          if (mine.license_selection !== undefined) {
            item.license_selection = mine.license_selection;
            item.license_draft = mine.license_draft;
          }
          item.confirm_version = !!(mine.confirm_version && !item.version_confirmed && mine.current_version === item.current_version);
          kept.push(item);
        }
        merged.instances = [...kept, ...merged.instances.filter((i) => !matched.has(i))];
        setBase(latest);
        setDraft(merged);
        requestKey.current = "";
        setConflict(false);
        setError(null);
      })
      .catch((e: Error) => setError(`拿最新资料失败，你填的都还在：${e.message}`))
      .finally(() => setMerging(false));
  };

  const bl = `bl-${base.customer_id}-${base.product_type}`;

  return (
    <>
      <div className="tk-d-bar">
        <button className="tk-btn primary" disabled={saving || conflict} onClick={save}>
          {saving ? "保存中…" : base.registered || direct ? "保存" : "建档"}
        </button>
        <button className="tk-btn" disabled={saving || merging} onClick={onCancel}>
          取消
        </button>
        <span className="muted cu-bar-note">{direct?.choices && `档案 #${base.customer_env_id} · `}{base.registered || direct ? "改完点保存，旧系统里同步生效" : `这家客户还没有${base.product_type}的环境资料，填好保存就建档了`}</span>
      </div>
      <div className={`tk-d-scroll cu-edit ${saving || merging ? "tk-form-busy" : ""}`}>
        <div ref={top} />
        {error && (
          <div className="tk-warn pt-err cu-err">
            <span>{error}</span>
            {conflict && (
              <button className="link" aria-label="合进最新资料" aria-busy={merging} disabled={merging} onClick={mergeLatest}>
                {merging ? "正在拿最新资料…" : "合进最新资料"}
              </button>
            )}
          </div>
        )}

        <div className="tk-sec">
          <h4>
            负责人
            {(["tech_support", "ops_support"] as PersonField[]).some(fromTask) && <span className="muted">来自售后任务的跟着任务走，这里不能改</span>}
          </h4>
          <div className="cu-people-grid">
            {(
              [
                ["tech_support", "技术支持"],
                ["ops_support", "运维负责人"],
                ["deploy_owner", "部署负责人"],
              ] as [PersonField, string][]
            ).map(([f, label]) => (
              <div key={f} className="cu-field">
                <span className="cu-label">{label}</span>
                {fromTask(f) ? (
                  <span className="cu-readonly">
                    {names(s?.[f as "tech_support"]).join("、") || "—"}
                    <small className="muted"> 来自售后任务</small>
                  </span>
                ) : (
                  <PeopleField value={draft[f]} onChange={(v) => change({ [f]: v })} />
                )}
              </div>
            ))}
          </div>
        </div>

        <div className="tk-sec">
          <h4>
            环境
            <span className="muted">{platform ? "数开平台登记过版本的环境只能归档，不能删除" : "每个环境单独登记版本、License 和文档"}</span>
          </h4>
          {versionsError && <p className="tk-warn">版本列表读取失败：{versionsError}，版本先不改，其它资料可以照常保存。</p>}
          {active.length === 0 && (
            <div className="cu-env cu-env-edit">
              <p className="muted cu-none">还没有具体环境，可以先登记产品文档，或者新增环境。</p>
              <DocsEditor docs={draft.documents} onChange={(documents) => change({ documents })} />
            </div>
          )}
          <div className="cu-envs">
            {active.map((i) => {
              const o = original(i);
              const typeLocked = !!o && (["PROD", "TEST"].includes(o.environment_type) || !!o.version_registered);
              const how = removal(i);
              const versionChanged = i.current_version !== (o?.current_version ?? "");
              return (
                <div key={i.client_key} className="cu-env cu-env-edit">
                  <div className="cu-env-head">
                    {typeLocked ? (
                      <b
                        title={
                          o?.version_registered
                            ? `登记过版本 ${o.current_version} 的环境不能改类型，请新增对应类型的环境`
                            : "生产、测试环境的类型固定，需要别的类型请新增环境"
                        }
                      >
                        {envLabel(i.environment_type)}
                      </b>
                    ) : (
                      <select
                        className="cu-type"
                        value={i.environment_type}
                        aria-label="环境类型"
                        onChange={(e) => updateInst(i.client_key, { environment_type: e.target.value, name: envLabel(e.target.value) })}
                      >
                        {ENV_TYPES.map(([k, v]) => (
                          <option key={k} value={k}>
                            {v}
                          </option>
                        ))}
                      </select>
                    )}
                    {i.is_primary ? (
                      <span className="pt-tag">主环境</span>
                    ) : (
                      <button className="link cu-small" onClick={() => updateInst(i.client_key, { is_primary: true })}>
                        设为主环境
                      </button>
                    )}
                    {how && (
                      <button
                        className="link cu-small cu-danger-link"
                        onClick={() => {
                          const label = instanceLabel(i);
                          const ok =
                            i.id <= 0 ||
                            window.confirm(
                              how === "archive"
                                ? `归档「${label}」？这个环境登记过版本，只能归档：版本、授权和历史记录都保留，以后可以恢复。保存后生效。`
                                : `删除「${label}」？这个环境的文件登记会一起删掉，关联的 License 不再保留。保存后生效，保存前可以撤销。`,
                            );
                          if (ok) updateInst(i.client_key, how === "archive" ? { archived: true } : { remove: true });
                        }}
                      >
                        {how === "archive" ? "归档" : i.id > 0 ? "删除环境" : "移除"}
                      </button>
                    )}
                  </div>
                  <div className="cu-form">
                    <label>
                      环境名称
                      <input value={i.name} onChange={(e) => updateInst(i.client_key, { name: e.target.value })} />
                    </label>
                    <label>
                      业务线
                      <input list={bl} value={i.business_line ?? ""} placeholder="不区分就留空，比如国内业务" onChange={(e) => updateInst(i.client_key, { business_line: e.target.value })} />
                    </label>
                    {platform && (
                      <div className="cu-field">
                        <span className="cu-label">当前 ED 版本</span>
                        {canVersion && versions ? (
                          <select
                            aria-label="当前 ED 版本"
                            value={i.current_version}
                            onChange={(e) => {
                              const v = e.target.value;
                              updateInst(i.client_key, {
                                current_version: v,
                                current_version_id: versions.find((x) => x.version === v)?.id ?? (v === o?.current_version ? o.current_version_id : 0),
                              });
                            }}
                          >
                            {!o?.current_version && <option value="">版本未登记</option>}
                            {o?.current_version && !versions.some((v) => v.version === o.current_version) && <option value={o.current_version}>{o.current_version}</option>}
                            {versions
                              .filter((v) => v.enabled || v.version === o?.current_version)
                              .map((v) => (
                                <option key={v.id} value={v.version}>
                                  {v.version}
                                  {v.customer_ids?.length ? "（这家客户的定制版）" : ""}
                                </option>
                              ))}
                          </select>
                        ) : (
                          <span className="cu-readonly">
                            <span className="cu-mono">{i.current_version || "版本未登记"}</span>
                            <small className="muted">{canVersion ? " 版本列表加载中…" : " 版本由运维或管理员登记"}</small>
                          </span>
                        )}
                        {canVersion && o && o.id > 0 && o.current_version_id > 0 && o.current_version && !o.version_confirmed && !versionChanged && (
                          <label className="cu-check">
                            <input type="checkbox" checked={!!i.confirm_version} onChange={(e) => updateInst(i.client_key, { confirm_version: e.target.checked })} />
                            已核实这是当前版本
                          </label>
                        )}
                      </div>
                    )}
                    <label className={platform ? "" : "cu-span2"}>
                      环境备注
                      <input value={i.memo} placeholder="选填" onChange={(e) => updateInst(i.client_key, { memo: e.target.value })} />
                    </label>
                    <div className="cu-span2 cu-field">
                      <span className="cu-label">当前 License</span>
                      {canLicense ? (
                        <LicensePicker
                          customerId={base.customer_id}
                          product={base.product_type}
                          instanceId={i.id}
                          environmentType={i.environment_type}
                          current={i.license}
                          selection={i.license_selection}
                          draft={i.license_draft}
                          onChange={(sel, rec) => updateInst(i.client_key, { license_selection: sel, license_draft: rec })}
                        />
                      ) : (
                        <span className="cu-readonly">
                          <LicenseLine state={i.license} />
                          <small className="muted"> License 由运维、实施、技术支持、BI 组或管理员登记</small>
                        </span>
                      )}
                    </div>
                    <div className="cu-span2 cu-field">
                      <span className="cu-label">环境文档</span>
                      <DocsEditor docs={i.documents} onChange={(documents) => updateInst(i.client_key, { documents })} />
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
          <datalist id={bl}>
            {lineOptions.map((x) => (
              <option key={x} value={x} />
            ))}
          </datalist>
          <button className="tk-btn cu-add-env" onClick={addEnv}>
            ＋ {platform ? "新增其他环境" : "新增环境"}
          </button>
          {removed.length > 0 && (
            <div className="tk-warn cu-removed">
              <p>下面的环境标记了删除，保存后生效：</p>
              {removed.map((i) => (
                <p key={i.client_key}>
                  {instanceLabel(i)}
                  <button className="link" onClick={() => updateInst(i.client_key, { remove: false })}>
                    撤销
                  </button>
                </p>
              ))}
            </div>
          )}
          {archived.length > 0 && (
            <div className="cu-sub">
              <h5>已归档的环境</h5>
              <ul className="cu-archived">
                {archived.map((i) => (
                  <li key={i.client_key}>
                    <span>{instanceLabel(i)}</span>
                    {platform && <span className="cu-mono muted">{i.current_version || "版本未登记"}</span>}
                    {canVersion && (
                      <button className="link cu-small" onClick={() => updateInst(i.client_key, { archived: false })}>
                        恢复
                      </button>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>

        <div className="tk-sec">
          <h4>产品备注</h4>
          <textarea className="cu-remark" rows={4} value={draft.remark} placeholder="补充说明（选填），每次修改都会留记录" onChange={(e) => change({ remark: e.target.value })} />
        </div>
      </div>
    </>
  );
}

/** 负责人：已选的人一个个列出来，点 × 去掉，点「添加」从旧系统的同事里选 */
function PeopleField({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const [picking, setPicking] = useState(false);
  const btn = useRef<HTMLButtonElement>(null);
  const list = names(value);
  return (
    <span className="cu-people">
      {list.map((n) => (
        <span key={n} className="chip">
          {n}
          <button type="button" className="link" aria-label={`去掉 ${n}`} onClick={() => onChange(list.filter((x) => x !== n).join(","))}>
            ×
          </button>
        </span>
      ))}
      <span className="pt-anchor">
        <button ref={btn} type="button" className="link cu-small" onClick={() => setPicking((v) => !v)}>
          {list.length ? "＋ 添加" : "＋ 选人"}
        </button>
        {picking && (
          <PeoplePicker
            anchor={btn}
            onClose={() => setPicking(false)}
            onPick={(p) => {
              setPicking(false);
              if (!list.includes(p.name)) onChange([...list, p.name].join(","));
            }}
          />
        )}
      </span>
    </span>
  );
}

/** 文档：每份一行，名称选填、链接必填 */
function DocsEditor({ docs, onChange }: { docs: InstanceDoc[]; onChange: (d: InstanceDoc[]) => void }) {
  return (
    <div className="cu-docs-edit">
      {docs.map((d, n) => (
        <div key={n} className="cu-doc-row">
          <input value={d.name} placeholder="名称（选填）" onChange={(e) => onChange(docs.map((x, k) => (k === n ? { ...x, name: e.target.value } : x)))} />
          <input
            value={d.url}
            placeholder="https://…"
            className={d.url.trim() && !safeURL(d.url) ? "cu-bad" : ""}
            onChange={(e) => onChange(docs.map((x, k) => (k === n ? { ...x, url: e.target.value } : x)))}
          />
          <button type="button" className="link" aria-label="删掉这份文档" onClick={() => onChange(docs.filter((_, k) => k !== n))}>
            ×
          </button>
        </div>
      ))}
      <button type="button" className="link cu-small" disabled={docs.length >= 50} onClick={() => onChange([...docs, { name: "", url: "" }])}>
        ＋ 添加文档
      </button>
    </div>
  );
}
