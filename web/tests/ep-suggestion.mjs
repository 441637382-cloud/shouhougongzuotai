// 独立 UI 验收。需本机 Playwright + Chromium，web 目录执行 node tests/ep-suggestion.mjs。
// 直接打包工单页并提供内存数据，浏览器禁止访问服务端。
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { build } from "esbuild";
const { chromium } = createRequire(import.meta.url)("playwright");
const bundle = await build({
  stdin: { loader: "tsx", resolveDir: process.cwd(), contents: `
    import { createRoot } from "react-dom/client";
    import { ImageViewerProvider } from "./src/ImageViewer";
    import { handleTickets } from "./src/demo/ticketMock";
    import "./src/styles.css";
    import TicketsPage from "./src/tickets/TicketsPage";
    const read = (path) => handleTickets("tickets/" + path, new URLSearchParams(), "GET", {});
    const t = read("t5");
    const mode = window.mode;
    if (mode !== "new") t.status = "doing";
    if (mode === "readonly") t.permissions = { can_edit:false, can_transfer:false, can_accept:false };
    if (mode === "pending") t.ep_submit_state = "unknown";
    if (mode === "missing" || mode === "new") t.customer_version = "";
    const item = read("t5/ep-matches").candidates[0];
    const possible = {...item, confidence:"possible", reason:"同客户，版本不同，请核对"};
    const other = {...possible, kind:"Feedback", name: "同类事项", id:101, url:item.url.replace("requirementdetail/Feature-100","advisedetail/Feedback-101")};
    let race = false;
    window.logs = [];
    window.fetch = async (url, init) => {
      const [path,query] = url.slice(5).split("?"), body = JSON.parse(init?.body || "{}"), method = init?.method || "GET";
      window.logs.push({path,method,body});
      if (!path.startsWith("tickets")) return Response.json([]);
      if (method === "POST") await new Promise(r=>setTimeout(r,75));
      if (path.endsWith("/ep-matches")) {
        if (mode === "error") return Response.json({detail:"无法查询"}, {status:403});
        const candidates = mode === "new" || race ? [item]
          : mode === "multiple" ? [possible, other] : mode === "pending" ? [item, other, {...other, id:102, name:t.title}] : [];
        return Response.json({candidates, revision:t.updated_at, complete:mode !== "partial", reason:"渠道未完成"});
      }
      if (path.endsWith("/ep-form") && mode === "missing")
        return Response.json({supported:false, advise:true, reason:"请先补齐客户实际版本"});
      if (path.endsWith("/ep-submit") && mode === "race") {
        race = true;
        return Response.json({detail:{duplicates:[item]}}, {status:409});
      }
      if (path.endsWith("/ep-submit") && mode === "disconnect") throw new TypeError("断开");
      if (path.endsWith("/ep-link") && mode === "multiple")
        return Response.json({detail:"标题已改变"}, {status:409});
      return Response.json(handleTickets(path,new URLSearchParams(query),method,body));
    };
    const open = mode === "create" ? null : {id:mode === "ticket" ? "t7":"t5",key:1};
    createRoot(document.querySelector("#root")).render(<ImageViewerProvider>
      <TicketsPage me={{id:"u-lisi",role:"admin"}} notify={()=>{}} open={open} onChanged={()=>{}} onOpenChat={()=>{}}/>
    </ImageViewerProvider>);
  `},
  write: false, bundle: true, outdir: "memory", jsx: "automatic", define: {"process.env.NODE_ENV":'"production"'},
});
const browser = await chromium.launch({headless:true});
const errors = [];
let page;
const button = (name) => page.getByRole("button", {name, exact:true});
const text = (value) => page.getByText(value,{exact:false}).first().waitFor();
const posts = async () => page.evaluate(() => window.logs.filter(r => r.method === "POST"));
const dialog = () => page.getByRole("dialog");
async function fit(name) {
  assert(await dialog().evaluate(el => el.scrollWidth <= el.clientWidth + 1 && el.getBoundingClientRect().right <= innerWidth + 1), name);
  if (process.env.CAPTURE_DIR) await page.screenshot({path: process.env.CAPTURE_DIR + "/" + name + ".png"});
}
async function run(mode, width=1280) {
  if (page) await page.close();
  page = await browser.newPage({viewport:{width,height:830}});
  page.setDefaultTimeout(3000);
  page.on("pageerror",e => errors.push(String(e)));
  await page.route("**/*",route=>route.abort());
  await page.setContent('<!doctype html><div id="root"></div>');
  await page.evaluate(({mode,width}) => {window.mode = mode; document.documentElement.dataset.theme = width === 360 ? "aurora":"plain";},{mode,width});
  await page.addStyleTag({content:bundle.outputFiles.find(f=>f.path.endsWith(".css")).text});
  await page.addScriptTag({content:bundle.outputFiles.find(f=>f.path.endsWith(".js")).text});
  if (mode === "create") return;
  await page.locator(".tk-d-head").waitFor();
  if (mode === "readonly") return;
  await button(({new:"查重 EP",pending:"核对 EP 建议",ticket:"提到 EP"})[mode] ?? "关联或提交 EP").click();
}
async function fill() {
  await text("提交 EP 产品建议");
  const submit = button("一键提交 EP 建议");
  await submit.waitFor();
  assert(await submit.isDisabled());
  await dialog().getByLabel("项目").selectOption("71");
  await dialog().getByLabel("处理模块").selectOption("2216");
  await dialog().getByLabel("是否承诺时间").selectOption("1");
  assert(await submit.isEnabled());
  assert.equal(await dialog().getByText("提完用泡泡通知", {exact:false}).count(),0);
  return submit;
}
try {
  for (const width of [360,1280]) {
    await run("new",width);
    await text("需求 · 高度匹配");
    await fit("new-"+width);
    assert.equal(await page.getByRole("radio").count(),0);
    assert.deepEqual(await posts(),[]);
    await button("我来接单").click();
    await page.getByRole("radio").check();
    await fit("match-"+width);
    assert.equal(await button("均非同一事项，继续填报").count(),0);
    await button("确认关联").dblclick();
    const link=page.getByRole("link",{name:"查看 EP 需求",exact:false});
    assert.match(await link.getAttribute("href"),/requirementdetail\/Feature-100$/);
    assert.deepEqual((await posts()).map(p=>p.path),["tickets/t5/accept","tickets/t5/ep-link"]);
    assert.equal((await posts())[1].body.kind,"Feature");
    assert((await posts())[1].body.revision);
    assert.equal(await page.evaluate(()=>window.logs.filter(r=>r.path.endsWith("/ep-matches")).length),2);
    assert((await posts())[1].body.name.includes("批量授权"));
    console.log("PASS 受理、零版本关联、双击、需求链接",width);
  }
  for (const [mode, message] of [["partial","查重未完成"],["error","查重失败"],["missing","请先补齐客户实际版本"],["pending","上次提交结果待核对"]]) {
    await run(mode);
    await text(message);
    assert.equal(await button("一键提交 EP 建议").count(),0);
    if (mode==="missing") await button("去补齐").waitFor();
    if (mode==="pending") {
      await text("需求 · 高度匹配");
      assert.equal(await page.getByRole("radio").count(),1);
    }
    assert.deepEqual(await posts(),[]);
    console.log("PASS 禁建",mode);
  }
  await run("readonly");
  assert.equal(await button("关联或提交 EP").count(),0);
  await run("multiple",360);
  await page.getByRole("radio").first().check();
  await button("确认关联").click();
  await text("标题已改变");
  await button("重新查重").click();
  await button("均非同一事项，继续填报").click();
  const submit=await fill();
  await fit("form-360");
  await submit.dblclick();
  assert.match(await page.getByRole("link",{name:"查看 EP 建议",exact:false}).getAttribute("href"),/advisedetail\/Feedback-/);
  const submits=(await posts()).filter(p=>p.path.endsWith("/ep-submit"));
  assert.equal(submits.length,1);
  const {project_id,handler_email,revision,dismissed_matches,notify,ignore_duplicates,extras}=submits[0].body;
  assert(revision && handler_email && !notify && !ignore_duplicates && project_id===71 && extras[11]===1);
  assert.deepEqual(dismissed_matches,["Feature-100","Feedback-101"]);
  console.log("PASS 只读权限、关联冲突、排除多条、建议提交、无通知、双击、建议链接");
  for (const [mode,message] of [["race","需求 · 高度匹配"],["disconnect","上次提交结果待核对"]]) {
    await run(mode);
    await (await fill()).click();
    await text(message);
    assert.equal(await button("一键提交 EP 建议").count(),0);
    assert.equal((await posts()).length,1);
    console.log("PASS 提交后禁止重建",mode);
  }
  await run("manual");
  await button("改为手工提").click();
  const legacy = page.getByPlaceholder("Advise-数字");
  for (const id of ["Ticket-1", "Feature-2", "Feedback-3", "1", "Advise-0"]) {
    await legacy.fill(id);
    assert(await button("记下单号").isDisabled());
  }
  await legacy.fill("Advise-1");
  assert(await button("记下单号").isEnabled());
  assert.deepEqual(await posts(),[]);
  console.log("PASS 手工入口只允许历史建议，拒绝错误类型与裸数字");
  await run("ticket");
  await button("一键提到 EP").waitFor();
  assert.equal(await page.evaluate(()=>window.logs.some(r=>r.path.endsWith("/ep-matches"))),false);
  console.log("PASS 研发支持工单仍走原路径");
  await run("create",360);
  await button("新建工单").click();
  await dialog().getByLabel("类型").selectOption("suggestion");
  await dialog().getByPlaceholder("【客户】【产品/业务模块】具体场景与问题").fill("附件支持选择格式");
  await button("保存并查重 EP").click();
  await text("提交 EP 产品建议");
  assert.equal((await posts()).length,1);
  assert(await page.evaluate(()=>window.logs.some(r=>r.path.endsWith("/ep-matches"))));
  console.log("PASS 手机新建入口仅保存并查重");
  assert.deepEqual(errors,[]);
} catch (err) {
  console.error(errors,(await page.locator("body").innerText()).slice(-650));
  throw err;
} finally {
  await browser.close();
}
