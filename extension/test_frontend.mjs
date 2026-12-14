#!/usr/bin/env node
import assert from "node:assert/strict";
import fs from "node:fs";
import { renderApprovalsPanel, renderWorkspaceList, renderActivityPanel } from "./src/renderers.js";

for (const [target, sidebar, field, permissions] of [
  ["firefox", "sidebar_action", "default_panel", ["nativeMessaging", "storage"]],
  ["chromium", "side_panel", "default_path", ["nativeMessaging", "sidePanel", "storage"]],
]) {
  const manifest = JSON.parse(fs.readFileSync(new URL(`manifest.${target}.json`, import.meta.url), "utf8"));
  assert.deepEqual(manifest.permissions, permissions);
  assert.equal(manifest[sidebar][field], "index.html");
  for (const key of ["host_permissions", "optional_host_permissions", "content_scripts", "web_accessible_resources", "externally_connectable"]) {
    assert.equal(Object.hasOwn(manifest, key), false);
  }
}

const html = fs.readFileSync(new URL("src/index.html", import.meta.url), "utf8");
const panel = fs.readFileSync(new URL("src/panel.js", import.meta.url), "utf8");
const htmlIds = [...html.matchAll(/\bid="([^"]+)"/g)].map(([, id]) => id);
assert.equal(new Set(htmlIds).size, htmlIds.length, "侧栏控件 ID 必须唯一");
for (const [, id] of panel.matchAll(/\$\("([^"]+)"\)/g)) assert.ok(htmlIds.includes(id), `侧栏缺少控件 ${id}`);

// 复用轻量 DOM 模拟，只保留侧栏测试所需的操作。
class MockElement {
  constructor(tagName) {
    this.tagName = tagName.toUpperCase();
    this.attrs = new Map();
    this.children = [];
    this.dataset = {};
    this._listeners = new Map();
    this._ownText = "";
    this.value = "";
  }

  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this._ownText = ""; }
  setAttribute(name, val) { this.attrs.set(name, String(val)); }
  removeAttribute(name) { this.attrs.delete(name); }
  addEventListener(type, fn) { this._listeners.set(type, fn); }
  dispatchEvent(event) { this._listeners.get(event.type)?.({ currentTarget: this, preventDefault() {}, ...event }); }
  set innerHTML(_) { assert.fail("渲染外部数据不能使用 HTML"); }
  get textContent() { return this._ownText + this.children.map((node) => node.textContent).join(""); }
  set textContent(val) { this.children = []; this._ownText = String(val); }
  all(tag) { return this.children.flatMap((node) => [...(node.tagName === tag ? [node] : []), ...node.all(tag)]); }
}

const nodes = new Map();
const node = (id) => {
  if (!nodes.has(id)) nodes.set(id, new MockElement("div"));
  return nodes.get(id);
};
globalThis.document = {
  documentElement: new MockElement("html"),
  createElement: (tag) => new MockElement(tag),
  getElementById: node,
};

const diff = '--- a.txt\n+++ a.txt\n+<img src=x onerror="throw 1">\n' + '+很长的一行\n'.repeat(300) + '最后一行\n';
const detail = '<script>不执行</script>';
const approvals = [{ id: "a1", action: "write_file", detail, diff }, { id: "a2", status: "cancelled" }];
const view = new MockElement("section");
const decisions = [];
renderApprovalsPanel(view, approvals, null, (...args) => decisions.push(args.slice(0, 2)));
assert.equal(decisions.length, 0, "渲染不能发起任何审批决策");
assert.equal(view.all("PRE")[0].textContent, diff, "完整保留行首、HTML 文本、尾行及换行");
assert.ok(view.textContent.includes(detail));
assert.deepEqual(view.all("IMG"), []);
assert.deepEqual(view.all("SCRIPT"), []);
assert.ok(view.textContent.includes("已取消"));
const [rejectWrite, approveWrite] = view.all("BUTTON");
const [writeDiff] = view.all("DETAILS");
assert.deepEqual([rejectWrite.textContent, approveWrite.textContent], ["仅本次拒绝", "仅本次批准"]);
assert.match(view.textContent, /先展开并核对改动对比/);
assert.equal(approveWrite.disabled, true);
// 模拟直接派发事件，验证未展开时不仅按钮禁用，处理器也不会批准。
writeDiff.dispatchEvent({ type: "toggle" });
approveWrite.dispatchEvent({ type: "click" });
assert.deepEqual(decisions, []);
rejectWrite.dispatchEvent({ type: "click" });
writeDiff.open = true;
writeDiff.dispatchEvent({ type: "toggle" });
assert.equal(approveWrite.disabled, false);
approveWrite.dispatchEvent({ type: "click" });
assert.deepEqual(decisions, [["a1", "deny_once"], ["a1", "allow_once"]]);

for (const [action, missing] of [["write_file", undefined], ["write_project_files", ""], ["apply_patch", " \n"], ["patch_project_files", {}]]) {
  renderApprovalsPanel(view, [{ id: action, action, diff: missing }], null, (id, decision) => {
    assert.equal(id, action);
    assert.equal(decision, "deny_once");
  });
  assert.match(view.textContent, /未收到文本改动对比，无法批准/);
  assert.deepEqual(view.all("BUTTON").map((btn) => btn.textContent), ["仅本次拒绝"]);
  view.all("BUTTON")[0].dispatchEvent({ type: "click" });
}

for (const readDiff of [undefined, diff]) {
  const readDecisions = [];
  renderApprovalsPanel(view, [{ id: "read", action: "read_file", diff: readDiff }], null, (_id, decision) => readDecisions.push(decision));
  const approveRead = view.all("BUTTON")[1];
  assert.equal(Boolean(approveRead.disabled), Boolean(readDiff));
  approveRead.dispatchEvent({ type: "click" });
  assert.deepEqual(readDecisions, readDiff ? [] : ["allow_once"]);
  if (readDiff) {
    const [details] = view.all("DETAILS");
    details.open = true;
    details.dispatchEvent({ type: "toggle" });
    approveRead.dispatchEvent({ type: "click" });
    assert.deepEqual(readDecisions, ["allow_once"]);
  }
}

renderWorkspaceList(view, [], true, () => {});
assert.match(view.textContent, /还没有登记目录/);
const removed = [];
renderWorkspaceList(view, [{ id: "demo", path: "/tmp/<span>" }], true, (id) => removed.push(id));
assert.equal(view.all("SPAN").length, 0);
assert.match(view.textContent, /\/tmp\/<span>/);
view.all("BUTTON")[0].dispatchEvent({ type: "click" });
assert.deepEqual(removed, []);
view.all("BUTTON")[1].dispatchEvent({ type: "click" });
assert.deepEqual(removed, ["demo"]);
renderActivityPanel(view, [{ action: "write_file", status: "approved" }], null, null, () => {});
assert.equal(view.all("SPAN")[0].textContent, "已批准");
assert.equal(view.all("SPAN")[0].attrs.get("data-tone"), "allow");

const origin = "chrome-extension://extension-id";
const sender = { id: "extension-id", url: `${origin}/index.html` };
const calls = [];
const dash = {
  service: { state: "ready" }, enforcement: "active", pendingCount: 1,
  projects: [{ id: "demo", path: "/tmp/demo" }], connections: [{ id: "c1" }], policies: [],
};
let offline = false;
let listener;
let externalListeners = 0;
const nativeReply = async (host, payload) => {
  assert.equal(host, "com.geminibridge.host");
  calls.push(payload);
  if (payload.op === "projects.add" && payload.path === "/not-found") {
    return { v: 1, ok: false, error: { code: "not_found", message: "目录不存在" } };
  }
  const data = {
    "dashboard.get": offline ? { service: { state: "offline" } } : dash,
    "approvals.list": payload.cursor ? { items: [approvals[1]] } : { items: [approvals[0]], nextCursor: "2" },
    "activity.list": { items: [] },
  }[payload.op];
  return { v: 1, ok: true, data: data ?? {} };
};
const runtime = {
  id: "extension-id",
  getURL: (file) => `${origin}/${file}`,
  onMessage: { addListener: (fn) => { listener = fn; } },
  onMessageExternal: { addListener: () => { externalListeners++; } },
  sendNativeMessage: (host, payload, callback) => { nativeReply(host, payload).then(callback); },
  sendMessage: (message) => new Promise((resolve) => listener(message, sender, resolve)),
};
globalThis.location = { protocol: "chrome-extension:" };
globalThis.chrome = { runtime };
await import("./src/background.js");
assert.equal(externalListeners, 0);
const send = (op, fields = {}, from = sender) => new Promise((resolve) => listener({ channel: "gemini-bridge-v1", op, ...fields }, from, resolve));
for (const from of [
  { ...sender, url: "https://example.org/index.html" },
  { ...sender, url: `${origin}/other.html` },
  { ...sender, id: "other-extension" },
]) assert.equal((await send("dashboard.get", {}, from)).error.code, "forbidden_origin");
assert.equal((await send("unknown")).error.code, "unsupported");
assert.equal((await send("approvals.decide", { id: "a1", decision: "allow_all" })).error.code, "invalid_decision");
assert.equal((await send("policy.save", { projectId: "demo", policy: { connectionId: "c1", read: "allow", write: "always" }, revision: 0 })).error.code, "invalid_policy");
assert.equal(calls.length, 0, "不能转发错误来源、未授权操作或超出范围的决策策略");
await send("policy.save", { projectId: "demo", policy: { connectionId: "c1", read: "allow", write: "allow" }, revision: 1 });
assert.deepEqual(calls.at(-1), { v: 1, op: "policy.save", projectId: "demo", policy: { connectionId: "c1", read: "allow", write: "allow" }, revision: 1 });
await send("policy.save", { projectId: "demo", policy: { connectionId: "c1", read: "allow", write: "ask", injected: true }, revision: 2 });
assert.deepEqual(calls.at(-1), { v: 1, op: "policy.save", projectId: "demo", policy: { connectionId: "c1", read: "allow", write: "ask" }, revision: 2 });
assert.deepEqual((await send("approvals.list")).data.items, approvals);

// 加载真实侧栏，验证只在人工提交后登记、拒绝，且错误反馈可见。
const realSetInterval = globalThis.setInterval;
const realSetTimeout = globalThis.setTimeout;
let tick;
globalThis.setInterval = (fn) => { tick = fn; };
globalThis.setTimeout = (...args) => realSetTimeout(...args).unref();
const settle = () => new Promise((resolve) => setImmediate(resolve));
try {
  node("policy-project").value = "demo";
  node("policy-connection").value = "c1";
  await import("./src/panel.js");
  await settle();
  assert.equal(node("service-label").textContent, "在线");
  assert.equal(node("policy-form").hidden, false);
  assert.equal(node("policy-write").value, "ask", "无策略时应显示每次询问");
  dash.policies = [{ projectId: "demo", policy: { connectionId: "c1", read: "allow" }, revision: 1 }];
  node("refresh-btn").dispatchEvent({ type: "click" });
  await settle();
  assert.equal(node("policy-write").value, "ask", "旧策略缺少写入字段时应显示每次询问");
  dash.policies[0].policy.write = "deny";
  node("refresh-btn").dispatchEvent({ type: "click" });
  await settle();
  assert.equal(node("policy-write").value, "deny", "保留已保存的显式写入禁止");
  dash.policies[0].policy.write = "allow";
  node("refresh-btn").dispatchEvent({ type: "click" });
  await settle();
  assert.equal(node("policy-write").value, "allow", "允许写入应正确回显");
  assert.equal(node("policy-read").value, "allow", "读取策略展示不变");
  assert.equal(calls.some((call) => call.op === "approvals.decide"), false);
  node("workspace-form").dispatchEvent({ type: "submit" });
  await settle();
  assert.match(node("toast").textContent, /完整路径/);
  node("workspace-path").value = "/not-found";
  node("workspace-form").dispatchEvent({ type: "submit" });
  await settle();
  assert.match(node("toast").textContent, /目录不存在/);
  assert.equal(node("workspace-path").value, "/not-found");
  node("workspace-path").value = "/valid";
  node("workspace-form").dispatchEvent({ type: "submit" });
  await settle();
  assert.ok(calls.some((call) => call.op === "projects.add" && call.path === "/valid"));
  assert.equal(node("workspace-path").value, "");
  const [reject, approve] = node("panel-approvals").all("BUTTON");
  assert.equal(approve.disabled, true);
  approve.dispatchEvent({ type: "click" });
  await settle();
  assert.equal(calls.some((call) => call.op === "approvals.decide"), false, "未展开时不得发送审批决定");
  reject.dispatchEvent({ type: "click" });
  await settle();
  assert.deepEqual(calls.filter((call) => call.op === "approvals.decide"), [{ v: 1, op: "approvals.decide", id: "a1", decision: "deny_once" }]);
  assert.match(node("toast").textContent, /已拒绝/);
  offline = true;
  tick();
  await settle();
  assert.equal(node("service-label").textContent, "离线");
  assert.match(node("global-banner").textContent, /本机服务离线/);
  assert.equal(node("workspace-add").disabled, true);
  assert.equal(node("panel-approvals").all("BUTTON").length, 0);
} finally {
  globalThis.setTimeout = realSetTimeout;
  globalThis.setInterval = realSetInterval;
}

// Firefox Native Messaging 使用 Promise；桌面桥接沿用现有方法名。
const api = await import("./src/api.js");
globalThis.browser = { runtime: { sendNativeMessage: nativeReply } };
offline = false;
assert.deepEqual(await api.getDashboard(), dash);
globalThis.location = { protocol: "http:", hostname: "127.0.0.1", search: "?desktop=1" };
const localCalls = [];
const local = (name, value = { ok: true }) => (...args) => { localCalls.push([name, ...args]); return value; };
globalThis.pywebview = { api: {
  dispatch: local("dispatch", { v: 1, ok: true, data: dash }),
  get_desktop_info: local("get_desktop_info", { lifecycle: "running", pendingLinks: 1, alwaysOnTop: false }),
  start_service: local("start_service"), stop_service: local("stop_service"), approve_link: local("approve_link"),
  pick_folder_and_add: local("pick_folder_and_add", { ok: false, cancelled: true }),
  set_always_on_top: local("set_always_on_top"), remove_project: local("remove_project"),
} };
assert.equal(api.isDesktopApp(), true);
assert.equal((await api.getDesktopInfo()).lifecycle, "running");
await api.startDesktopService();
await api.stopDesktopService();
await api.approveLink("pairing-code");
assert.deepEqual(await api.pickFolderAndAdd(), { ok: false, cancelled: true });
await api.setAlwaysOnTop(true);
await api.removeWorkspace("demo");
assert.deepEqual(localCalls, [
  ["get_desktop_info"], ["start_service"], ["stop_service"], ["approve_link", "pairing-code"],
  ["pick_folder_and_add"], ["set_always_on_top", true], ["remove_project", "demo"],
]);
console.log("[test_frontend] ALL PASSED（双端权限、后台来源和操作白名单、完整文本差异、Diff 审批门槛、人工审批、目录登记与注销、离线和桌面桥接）");
