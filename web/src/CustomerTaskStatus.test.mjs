import assert from "node:assert/strict";
import { build } from "esbuild";
import { fileURLToPath } from "node:url";
import test from "node:test";

const bundle = await build({
  entryPoints: [fileURLToPath(new URL("./CustomerTaskStatus.tsx", import.meta.url))],
  bundle: true, write: false, format: "esm", platform: "node", define: { "process.env.NODE_ENV": '"production"' },
});
const { productStates } = await import("data:text/javascript;base64," + Buffer.from(bundle.outputFiles[0].contents).toString("base64"));

const row = { customer_name: "示例", service_products: [
  { product_type: "数开平台", state: "published", task_ids: [1, 2] },
  { product_type: "有数BI", state: "in_progress", tech_support: "不展示" },
] };
const read = (items, total = items.length) => productStates({ items, total }, "示例");

test("只取完整同名客户的产品和状态，忽略子串与负责人", () => {
  assert.deepEqual(read([{ ...row, customer_name: "示例二" }, row]), [
    { product: "数开平台", label: "待认领" }, { product: "有数BI", label: "进行中" },
  ]);
});
test("重名、同名前缀和结果不完整均不猜测", () => {
  assert.deepEqual(read([row, row]), []);
  assert.deepEqual(read([{ ...row, customer_name: "示例二" }]), []);
  assert.deepEqual(read([row], 101), []);
  assert.deepEqual(read(null, 0), []);
});
test("缺失状态、冲突、明确未关联与结束分开", () => {
  assert.deepEqual(read([{ ...row, service_products: null }]), []);
  for (const [state, label] of [["unlinked", "未关联服务任务"], ["unknown", "待核实"],
    ["completed", "已结束"], ["other", "状态未提供"], [undefined, "状态未提供"]]) {
    assert.deepEqual(read([{ ...row, service_products: [{ product_type: "甲", state }] }]), [{ product: "甲", label }]);
  }
  assert.deepEqual(read([{ ...row, service_products: [{ product_type: "甲", state: "completed" },
    { product_type: "甲", state: "published" }] }]), [{ product: "甲", label: "待核实" }]);
});
