import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const { outputFiles } = await build({
  entryPoints: [fileURLToPath(new URL("./environmentLink.ts", import.meta.url))],
  bundle: true, write: false, format: "esm", platform: "node",
});
const { cardProduct, environmentRow, listedInstances, matchesWorkspace } = await import("data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64"));
const name = "模拟客户";
const card = { link: { customer: name, candidates: [] }, profile: { name, environments: [{ product: "数据中台" }, { product: "有数BI" }] } };
const detail = { id: 33, customer_id: 1, product_type: "有数BI" };
test("列表已登记、详情资料未填时只接受同一档案的完全相同实例集合", () => {
  const a = { id: 1, environment_type: "PROD", archived: false };
  const b = { id: 2, environment_type: "TEST", archived: false };
  const instanceKey = listedInstances({ workspace: { registered: true, instances: [a, b] } });
  const link = { name, id: 1, product: "有数BI", environmentId: 33, instanceKey };
  const ws = { customer_name: name, customer_id: 1, product_type: "有数BI", customer_env_id: 33, registered: false, instances: [b, a] };
  assert.equal(matchesWorkspace(link, ws), true);
  for (const change of [{ customer_id: 2 }, { customer_name: name + "二" }, { product_type: "数开平台" },
    { customer_env_id: 8 }, { registered: undefined }, { registered: "false" }]) {
    assert.equal(matchesWorkspace(link, { ...ws, ...change }), false);
  }
  for (const instances of [[], [a], [a, a], [a, { ...b, id: 0 }], [a, { ...b, environment_type: "PROD" }],
    [a, { ...b, archived: true }], [a, { ...b, id: 3 }], [a, { ...b, id: "2" }]]) {
    assert.equal(matchesWorkspace(link, { ...ws, instances }), false);
  }
  assert.equal(listedInstances({ workspace: { registered: false, instances: [a, b] } }), undefined);
  assert.equal(listedInstances({ workspace: { registered: true, instances: [{ ...a, archived: true }] } }), undefined);
});
const row = { customer_id: 1, customer_name: name, details: [detail] };
const lookup = (rows, total = rows.length) => environmentRow(rows, total, name, "有数BI");

test("仅允许档案中唯一明确的产品，拒绝歧义及未绑定", () => {
  assert.deepEqual(cardProduct(card, "数据中台"), { name, product: "数开平台" });
  assert.deepEqual(cardProduct(card, "有数BI"), { name, product: "有数BI" });
  assert.equal(cardProduct(card, "知数"), undefined);
  for (const link of [{ customer: null }, { customer: "另一家" }, { customer: name, candidates: [name, "另一家"] }])
    assert.equal(cardProduct({ ...card, link }, "有数BI"), undefined);
  const profile = { name, environments: [...card.profile.environments, { product: "数开平台" }] };
  assert.equal(cardProduct({ ...card, profile }, "数据中台"), undefined);
});

test("同名、截断或其他客户不跳转，名称相似时只接受完整同名", () => {
  const other = { ...row, customer_name: name + "分公司" };
  assert.deepEqual(lookup([other, row]), { row, environmentId: 33 });
  assert.equal(lookup([other]), undefined);
  assert.equal(lookup([row, row]), undefined);
  assert.equal(lookup([row], 51), undefined);
  assert.equal(lookup([{ ...row, customer_name: name + " " }]), undefined);
});

test("拒绝仅任务条目、跨客户、产品不符、重复产品及未登记环境", () => {
  for (const details of [null, [], [detail, detail], [{ ...detail, customer_id: 3 }], [{ ...detail, product_type: "数开平台" }]])
    assert.equal(lookup([{ ...row, details, service_products: [detail] }]), undefined);
  assert.equal(environmentRow([row], 1, name, "有数BI", true), undefined);
  for (const registered of [true, false]) {
    const full = { ...row, details: [{ ...detail, workspace: { registered } }] };
    assert.equal(environmentRow([full], 1, name, "有数BI", true)?.row, registered ? full : undefined);
  }
});

test("详情只接受同客户、同产品、同登记编号且仍在登记的环境", () => {
  const link = { name, id: 1, product: "有数BI", environmentId: 33 };
  const valid = { customer_name: name, customer_id: 1, product_type: "有数BI", customer_env_id: 33, registered: true };
  assert.ok(matchesWorkspace(link, valid));
  for (const field of Object.keys(valid)) {
    assert.equal(matchesWorkspace(link, { ...valid, [field]: undefined }), false);
    assert.equal(matchesWorkspace(link, { ...valid, [field]: field === "registered" ? false : "其他" }), false);
  }
});

test("不同编号的同产品只返回选档范围，重复编号或跨客户不可选", () => {
  const other = { ...detail, id: 21 };
  for (const details of [[detail, other], [other, detail]]) {
    const multi = { ...row, details };
    const hit = lookup([multi]);
    assert.equal(hit.environmentId, null);
    assert.deepEqual(hit.choices, [21, 33]);
    assert.equal(matchesWorkspace({ ...hit, name, id: 1, product: "有数BI" }, {
      customer_name: name, customer_id: 1, product_type: "有数BI", customer_env_id: 21, registered: true,
    }), false);
  }
  for (const invalid of [{ id: 0 }, { id: 33 }, { customer_id: 99 }, { id: Number.MAX_SAFE_INTEGER + 1 }]) {
    assert.equal(lookup([{ ...row, details: [detail, { ...other, ...invalid }] }]), undefined);
  }
});
