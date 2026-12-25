import { Fragment, useEffect, useState } from "react";
import { portal, PortalError } from "./portal/api";
import type { CustomerCard } from "./api";
import type { CustomerRow } from "./portal/customers/api";

// 只用客户资料按产品聚合的服务任务状态。维保日期、群名、产品别名都不能替代任务状态。
const labels = new Map([
  ["in_progress", "进行中"], ["published", "待认领"], ["completed", "已结束"],
  ["unknown", "待核实"], ["unlinked", "未关联服务任务"],
]);
type Row = { product: string; label: string };
type Page = { items: CustomerRow[] | null; total: number };

export function productStates(page: Page, name: string): Row[] {
  const items = page.items ?? [];
  // 门户按名称模糊搜索。只接受完整结果集里唯一的同名客户。
  if (!name || items.length !== page.total) return [];
  const exact = items.filter((item) => item.customer_name.trim() === name);
  if (exact.length !== 1) return [];
  const rows = new Map<string, string>();
  for (const service of exact[0].service_products ?? []) {
    const product = service.product_type?.trim();
    if (!product) continue;
    const label = labels.get(service.state) ?? "状态未提供";
    rows.set(product, rows.has(product) && rows.get(product) !== label ? "待核实" : label);
  }
  return Array.from(rows, ([product, label]) => ({ product, label }));
}

export default function CustomerTaskStatus({ card }: { card: CustomerCard }) {
  const name = card.link.customer?.trim();
  const [result, setResult] = useState<Row[] | string>("加载中…");
  useEffect(() => {
    if (!name) return;
    const request = new AbortController();
    const query = new URLSearchParams({ customer_name: name, service_only: "true", page: "1", page_size: "100" });
    setResult("加载中…");
    // 切会话时父组件会清空上一份档案，等该次更新落定再查。
    const timer = window.setTimeout(() => {
      portal<Page>(`customer-envs/customers?${query}`, { signal: request.signal, cache: "no-store" })
        .then((page) => {
          if (request.signal.aborted) return;
          const rows = productStates(page, name);
          setResult(rows.length ? rows : "暂无可核实的服务任务状态");
        })
        .catch((e: unknown) => {
          if (request.signal.aborted) return;
          setResult(e instanceof PortalError && e.status === 403 ? "当前账号无权查看" : "服务任务状态暂时无法加载");
        });
    }, 0);
    return () => {
      window.clearTimeout(timer);
      request.abort();
    };
  }, [name, card]);

  if (!name) return null;
  return (
    <section className="cc-sec" aria-label="服务任务状态">
      <h4>服务任务状态</h4>
      {typeof result === "string" ? <p className="cc-tip">{result}</p> : (
        <dl className="kv">{result.map(({ product, label }) => (
          <Fragment key={product}>
            <dt>{product}</dt><dd>{label}</dd>
          </Fragment>
        ))}</dl>
      )}
    </section>
  );
}
