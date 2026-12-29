import assert from "node:assert/strict";
import test from "node:test";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { build } from "esbuild";

const { outputFiles } = await build({
  entryPoints: [fileURLToPath(new URL("./MessageBody.tsx", import.meta.url))],
  bundle: true, write: false, format: "cjs", platform: "node", external: ["react", "react/*"],
});
const mod = { exports: {} };
new Function("module", "require", outputFiles[0].text)(mod, createRequire(import.meta.url));
const image = (id) => ({ kind: "image", attachment: { id, mime: "image/png", filename: id + ".png", size: 1 } });
function render(items, extra = {}) {
  const message = { id: "demo", channel: "wecom", msg_type: "text", content: "前文[图片]后文[图片]",
    record: { mixed: true, items, ...extra } };
  return renderToStaticMarkup(React.createElement(mod.exports.default, { message, onChanged() {} }));
}

test("正文按文字与多图顺序呈现，不误标转发", () => {
  const html = render([{kind:"text",text:"前文"},image("one"),{kind:"text",text:"后文"},image("two")]);
  assert.match(html, /前文.*one.png.*后文.*two.png/);
  assert.doesNotMatch(html, /转发的聊天记录|重新加载/);
});
test("旧消息按需加载，部分失败保留已显示的图，超限不重试", () => {
  assert.match(render([{kind:"image"}],{on_demand:true}), /加载图片/);
  assert.match(render([image("one"),{kind:"image",error:"暂时无法加载"}],{retryable:true}), /one.png.*重新加载/);
  assert.doesNotMatch(render([{kind:"image",error:"超过限制"}]), /重新加载/);
});
test("普通转发记录仍用原卡片", () => {
  assert.match(render([{kind:"text",text:"示例"}],{mixed:false,title:"记录"}),/转发的聊天记录/);
});
