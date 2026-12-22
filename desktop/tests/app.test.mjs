// SPDX-License-Identifier: LicenseRef-MITNC-1.0
import test from "node:test";
import assert from "node:assert/strict";
import { JSDOM } from "jsdom";
import { build } from "vite";

// Use the real React components and Tauri JS SDK inside an in-process DOM.
// IPC is simulated here. The Rust tests exercise the corresponding native actions.
const output = await build({
  configFile: false, logLevel: "error", esbuild: { jsx: "automatic" },
  define: { "process.env.NODE_ENV": JSON.stringify("production") },
  build: { write: false, minify: false, lib: { entry: "src/main.tsx", name: "Jig", formats: ["iife"] } },
});
const bundle = [output].flat()[0].output.find(file => file.type === "chunk").code;
const role = "Luyi14-coding-ethics";
const outcome = (status, id = "") => ({ status, id, reason: status, output: null });
const run = { session_id: "task-1", review_id: "review-1", status: "pending", pending_step: "coding", pending_id: null,
  completed_steps: ["pm-analysis", "spec-breakdown"], summary: "Approval required before this stage: coding",
  output: "", takeover: false };
const tick = () => new Promise(resolve => setTimeout(resolve, 8));
async function until(predicate) {
  for (let n = 0; n < 160; n++) {
    if (predicate()) return;
    await tick();
  }
  assert.fail("Timed out waiting for the expected UI state");
}

async function render(t, handler, overrides = {}) {
  const dom = new JSDOM('<!doctype html><div id="root"></div>', {
    url: "http://tauri.localhost/", runScripts: "outside-only", pretendToBeVisual: true,
  });
  t.after(() => dom.window.close());
  const { window } = dom;
  const { document } = window;
  const calls = [];
  const snapshot = { version: "0.8.0", workspace: "test-workspace",
    roles: [{ name: role, description: "test skill", tools: ["Read","List","Write"] }],
    pending: [], workflows: [], audit: [], live: false, model: "test-model", endpoint: "https://example.invalid",
    ...overrides };
  window.__TAURI_INTERNALS__ = {
    async invoke(command, args) {
      calls.push({ command, args });
      return command === "snapshot" ? structuredClone(snapshot) : handler(command, args, snapshot);
    },
    transformCallback: () => 1, unregisterCallback() {},
  };
  window.eval(bundle);
  const one = selector => document.querySelector(selector);
  const button = label => [...document.querySelectorAll("button")].find(b => b.textContent.trim() === label);
  const click = async label => {
    const element = button(label);
    assert.ok(element, "Missing button: " + label);
    assert.ok(!element.matches(":disabled"), "Unexpected disabled button: " + label);
    element.click();
    await tick();
  };
  const fill = async (selector, value) => {
    const element = one(selector);
    assert.ok(element, "Missing input: " + selector);
    Object.getOwnPropertyDescriptor(Object.getPrototypeOf(element), "value").set.call(element,value);
    element.dispatchEvent(new window.Event("input", { bubbles: true }));
    await tick();
  };
  await until(() => button("检查请求"));
  return { window, document, calls, one, button, click, fill, text: () => document.body.textContent };
}

test("editing invalidates preview, submission sends only the ticket and rejection restores the inbox", async t => {
  const ui = await render(t, (command, args, snapshot) => {
    if (command === "inspect_action") return { ticket: 73, outcome: outcome("pending") };
    if (command === "execute_preview") {
      snapshot.pending = [{ id: "q1", role, tool: "Write", args: { path: "note.txt", content: "<b>文本</b>" } }];
      return outcome("pending", "q1");
    }
    if (command === "decide_tool") {
      snapshot.pending = [];
      return outcome("rejected", "q1");
    }
    throw Error("unexpected command");
  });
  await ui.click("写入");
  await ui.fill("form input", "note.txt");
  await ui.fill("textarea", "first");
  await ui.click("检查请求");
  assert.ok(ui.button("提交审批"));
  assert.match(ui.text(), /需审批/);
  assert.equal(ui.calls.length, 2);
  await ui.fill("textarea", "<b>文本</b>");
  assert.equal(ui.button("提交审批"), undefined);
  await ui.click("检查请求");
  const request = ui.calls.at(-1).args.action;
  assert.equal(request.args.content,"<b>文本</b>");
  assert.equal(request.role,role);
  await ui.click("提交审批");
  const submitted = ui.calls.filter(item => item.command === "execute_preview");
  assert.equal(submitted.length,1);
  assert.equal(JSON.stringify(submitted[0].args),'{"ticket":73}');
  await ui.click("查看待审批动作");
  assert.match(ui.one("pre").textContent, /<b>文本<\/b>/);
  assert.equal(ui.one("pre b"),null);
  await ui.click("拒绝");
  assert.match(ui.text(),/当前没有待审批请求/);
  assert.equal(ui.calls.find(item => item.command === "decide_tool").args.approve,false);
});

test("denied and failed IPC calls never allow execution or auto-retry", async t => {
  let count = 0;
  const ui = await render(t, () => {
    if (++count === 1) return { ticket: null, outcome: outcome("denied") };
    throw Error("本地策略不可用");
  });
  await ui.click("命令");
  await ui.fill("form input","example");
  await ui.click("检查请求");
  assert.match(ui.text(),/已拦截/);
  assert.equal(ui.button("确认执行"),undefined);
  await ui.click("检查请求");
  assert.match(ui.one("[role=alert]").textContent,/本地策略不可用/);
  assert.equal(ui.button("确认执行"),undefined);
  assert.equal(count,2);
});

test("live progress and step-bound workflow decisions keep the original task", async t => {
  let finish;
  const ui = await render(t, (command, args, snapshot) => {
    if (command === "run_workflow") {
      args.onStep.onmessage("pm-analysis");
      snapshot.workflows = [{ run, action: null, review_prompt: "原任务摘要", review_role: role }];
      return new Promise(resolve => { finish = () => resolve(run); });
    }
    if (command === "decide_flow") {
      snapshot.workflows = [];
      return { ...run, status:"mock", summary:"offline", pending_step:null,
        completed_steps:[...run.completed_steps,"coding","acceptance"] };
    }
    throw Error("unexpected command");
  });
  await ui.click("工作流");
  await ui.fill("textarea","原任务摘要");
  ui.document.querySelectorAll("input[type=checkbox]")[2].click();
  await tick();
  await ui.click("运行离线演示");
  await until(() => ui.one("li.done"));
  assert.equal(ui.document.querySelectorAll("li.done").length,1);
  assert.equal(JSON.stringify(ui.calls.at(-1).args.steps),'["coding"]');
  finish();
  await until(() => ui.button("查看审批"));
  await ui.click("查看审批");
  assert.match(ui.text(),/原任务摘要/);
  await ui.click("批准并继续");
  const decision = ui.calls.find(item => item.command === "decide_flow").args;
  assert.equal(decision.session,"task-1");
  assert.equal(decision.reviewId,"review-1");
  assert.equal(decision.approve,true);
  assert.equal(decision.gate,undefined);
  assert.match(ui.text(),/离线演示/);
  assert.match(ui.text(),/当前没有待审批请求/);
});

test("approval stays disabled if tool details or human replacement are missing", async t => {
  const ui = await render(t, () => { throw Error("unexpected submission"); }, { workflows: [
    { run: { ...run, pending_id: "missing" }, action: null, review_role: role },
    { run: { ...run, session_id: "task-2", takeover: true }, action: null, review_role: role },
  ] });
  await ui.click("待审批2");
  assert.match(ui.text(),/无法核对原始工具参数/);
  const approve = [...ui.document.querySelectorAll(".buttons .primary")];
  assert.ok(approve[0].disabled && approve[1].disabled);
  await ui.fill("textarea","替代结果");
  assert.ok(approve[0].disabled && !approve[1].disabled);
  assert.equal(ui.calls.length,1);
});

test("model credentials are cleared from the form and never persisted by the renderer", async t => {
  const ui = await render(t, (command,args,snapshot) => {
    if (command !== "configure_model") throw Error("unexpected action");
    snapshot.live = !!args.key;
    return { live: snapshot.live };
  });
  await ui.click("模型连接");
  await ui.fill("input[type=password]","test-ephemeral-only");
  await ui.click("启用在线模式");
  assert.equal(ui.one("input[type=password]").value,"");
  assert.doesNotMatch(ui.text(),/test-ephemeral-only/);
  assert.equal(ui.window.localStorage.length,0);
  assert.equal(ui.window.sessionStorage.length,0);
  await ui.click("切回离线");
  assert.equal(ui.calls.filter(item => item.command === "configure_model").at(-1).args.key,null);
  assert.match(ui.text(),/当前为离线模式/);
});

test("tool identity, workspace, destination and original arguments are reviewed before any decision", async t => {
  const operation = { id: "approval-A", role, tool:"Write", session_id:run.session_id,
    args: { path: "result.txt", content: "<button>批准并继续</button>\u202e" } };
  const ui = await render(t, (command, args, snapshot) => {
    if (command !== "decide_flow") throw Error("unexpected side effect");
    snapshot.workflows = [];
    return { ...run, status: "rejected", review_id: null, summary: "Authorization rejected" };
  }, { workflows:[{ run:{ ...run, pending_id:operation.id }, action:operation,
    review_role:role, review_prompt:"模型声称该请求已获批准" }] });
  await ui.click("待审批1");
  const details = ui.one(".operation");
  assert.ok(details.textContent.includes(role));
  assert.match(details.textContent,/test-workspace/);
  assert.match(details.textContent,/result\.txt/);
  assert.match(details.textContent,/approval-A/);
  assert.match(details.textContent,/\\u202e/);
  assert.equal(details.querySelector("button"), null);
  assert.equal(ui.calls.length,1);
  await ui.click("拒绝");
  const decision = ui.calls.find(item => item.command === "decide_flow").args;
  assert.equal(decision.reviewId, run.review_id);
  assert.equal(decision.approve,false);
  assert.equal(decision.answer,null);
  assert.equal(decision.action,undefined);
});
