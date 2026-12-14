// 浏览器原生侧栏和桌面伴侣共用的本机控制台。
import * as client from "./client.js";
import { el, renderActivityPanel, renderApprovalsPanel, renderWorkspaceList } from "./renderers.js";

const $ = (id) => document.getElementById(id);
const TABS = ["approvals", "permissions", "overview", "activity"];
const THEMES = ["auto", "light", "dark"];
const state = { dashboard: null, desktop: null, ready: false, policyRevision: 0, activities: [], activityCursor: null };
const rendered = new Map();
let refreshing;
let busy = false;
let toastTimer;

function toast(message, tone = "info") {
  const node = $("toast");
  node.textContent = message;
  node.dataset.tone = tone;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 4200);
}

function setTheme(theme) {
  if (theme === "auto") document.documentElement.removeAttribute("data-theme");
  else document.documentElement.dataset.theme = theme;
  $("theme-toggle").title = `切换深浅色主题（当前：${{ auto: "自动", light: "浅色", dark: "深色" }[theme]}）`;
  try { localStorage.setItem("gemini_bridge_theme", theme); } catch {}
}

function setActiveTab(name, focus = false) {
  for (const tab of TABS) {
    const selected = tab === name;
    const button = $(`tab-${tab}`);
    button.setAttribute("aria-selected", String(selected));
    button.tabIndex = selected ? 0 : -1;
    $(`panel-${tab}`).hidden = !selected;
    if (selected && focus) button.focus();
  }
}

function renderWhenChanged(key, data, render) {
  const signature = JSON.stringify(data);
  if (rendered.get(key) === signature) return;
  render();
  rendered.set(key, signature);
}

function setOptions(id, rows) {
  renderWhenChanged(id, rows, () => {
    const select = $(id);
    const previous = select.value;
    select.replaceChildren(...rows.map(({ id, label }) => el("option", { value: id, text: label || id })));
    if (rows.some((row) => row.id === previous)) select.value = previous;
  });
}

function syncPolicy(reset = false) {
  const { projects = [], connections = [], policies = [] } = state.dashboard ?? {};
  setOptions("policy-connection", connections.map(({ id, label }) => ({ id, label })));
  setOptions("policy-project", projects.map(({ id }) => ({ id })));
  const connectionId = $("policy-connection").value;
  const projectId = $("policy-project").value;
  const enabled = state.ready && Boolean(projectId && connectionId);
  $("policy-form").hidden = !enabled;
  $("policy-hint").textContent = enabled ? "“允许写入”会跳过本机二次确认直接落盘（仍需在 Gemini 网页端确认），请仅对信任目录开启。" : !state.ready
    ? "本机权限服务离线或未就绪，无法修改策略。"
    : !projectId ? "请先登记一个本机目录。" : "请先配对一个 OAuth 连接。";
  if (reset) rendered.delete("policy-selection");
  renderWhenChanged("policy-selection", [connectionId, projectId], () => {
    const row = policies.find((item) => item.projectId === projectId && item.policy?.connectionId === connectionId);
    state.policyRevision = row?.revision ?? 0;
    $("policy-read").value = ["allow", "ask", "deny"].includes(row?.policy?.read) ? row.policy.read : "deny";
    $("policy-write").value = ["allow", "ask", "deny"].includes(row?.policy?.write) ? row.policy.write : "ask";
  });
}

function renderDashboard(error, resetPolicy) {
  const { service, projects = [], connections = [], pendingCount = 0 } = state.dashboard ?? {};
  const online = service?.state === "ready";
  $("service-pill").dataset.state = online ? "ready" : "offline";
  $("service-label").textContent = online ? "在线" : "离线";
  $("global-banner").textContent = error || (!online ? "本机服务离线。启动本机服务后可刷新状态。" : !state.ready ? "本机权限服务尚未就绪。" : "");
  $("global-banner").hidden = !$("global-banner").textContent;
  $("badge-approvals").textContent = pendingCount;
  $("badge-approvals").hidden = pendingCount <= 0;
  $("pending-callout").hidden = pendingCount <= 0;
  $("pending-callout-text").textContent = `${pendingCount} 项操作等待人工确认`;
  $("workspace-add").disabled = !state.ready;
  renderWhenChanged("projects", [projects, state.ready], () =>
    renderWorkspaceList($("workspace-list"), projects, state.ready, (id, button) => runAction(button, "注销目录失败", async () => {
      await client.removeWorkspace(id);
      return "已注销目录，不会删除本机文件。";
    })));
  renderWhenChanged("overview", [online, state.ready, service?.version, projects.length, connections.length], () => {
    $("panel-overview").replaceChildren(el("div", { class: "card" }, [
      el("h2", { class: "section-title", text: "本机状态" }),
      el("p", { text: `服务：${online ? "在线" : "离线"}${service?.version ? ` · ${service.version}` : ""}` }),
      el("p", { text: `权限服务：${state.ready ? "已就绪" : "未就绪"}` }),
      el("p", { text: `已登记目录：${projects.length} · 已配对连接：${connections.length}` }),
    ]));
  });
  syncPolicy(resetPolicy);
}

function renderDesktop(error) {
  if (!client.IS_DESKTOP) return;
  const info = state.desktop;
  const lifecycle = info?.lifecycle ?? "stopped";
  const labels = { stopped: "已停止", starting: "启动中", running: "运行中", stopping: "停止中", error: "启动失败" };
  $("desktop-bar").hidden = false;
  $("desktop-lifecycle-badge").textContent = error || info?.startupError || labels[lifecycle] || lifecycle;
  $("desktop-service-controls").hidden = !info?.canControlService;
  $("desktop-service-start").disabled = ["starting", "running", "stopping"].includes(lifecycle);
  $("desktop-service-stop").disabled = !["starting", "running"].includes(lifecycle);
  $("desktop-pair-form").hidden = lifecycle !== "running";
  $("desktop-pair-submit").textContent = info?.pendingLinks > 0 ? `批准配对（${info.pendingLinks}）` : "批准配对";
  const endpoint = lifecycle === "running" && info?.origin ? `${info.origin}/mcp` : "";
  $("desktop-endpoint").textContent = endpoint;
  $("desktop-endpoint").hidden = !endpoint;
  $("pin-toggle").hidden = !info;
  $("pin-toggle").setAttribute("aria-pressed", String(Boolean(info?.alwaysOnTop)));
  $("desktop-add-folder").hidden = !info;
}

function renderActivity(error = null) {
  renderWhenChanged("activity", [state.activities, error, state.activityCursor], () =>
    renderActivityPanel($("panel-activity"), state.activities, error, state.activityCursor, (button) =>
      runAction(button, "读取活动失败", async () => {
        const page = await client.listActivity(state.activityCursor);
        state.activities.push(...(page?.items ?? []));
        state.activityCursor = page?.nextCursor ?? null;
        renderActivity();
      }, false)));
}

function refreshAll(resetPolicy = false) {
  if (refreshing) return refreshing;
  $("refresh-btn").disabled = true;
  refreshing = (async () => {
    const [dash, desktop] = await Promise.allSettled([
      client.getDashboard(), client.IS_DESKTOP ? client.getDesktopInfo() : null,
    ]);
    state.dashboard = dash.value ?? null;
    state.desktop = desktop.value ?? null;
    state.ready = state.dashboard?.service?.state === "ready" && state.dashboard?.enforcement === "active";
    renderDashboard(dash.reason?.message, resetPolicy);
    renderDesktop(desktop.reason?.message);
    const [approvals, activity] = await Promise.allSettled(state.ready
      ? [client.listApprovals(), client.listActivity()]
      : [null, null]);
    const offline = !state.ready ? "本机权限服务不可用，暂时无法读取。" : null;
    const items = approvals.value?.items ?? [];
    const approvalError = approvals.reason ? `读取审批失败：${approvals.reason.message}` : offline;
    renderWhenChanged("approvals", [items, approvalError], () =>
      renderApprovalsPanel($("panel-approvals"), items, approvalError, (id, decision, button) =>
        runAction(button, "处理审批失败", async () => {
          await client.decideApproval(id, decision);
          return decision === "allow_once" ? "已批准（仅本次）。" : "已拒绝（仅本次），请求不会执行。";
        })));
    const fresh = activity.value?.items ?? [];
    const ids = new Set(fresh.map(({ id }) => id));
    const previousTail = state.activities.length > fresh.length && state.ready;
    state.activities = previousTail ? [...fresh, ...state.activities.filter(({ id }) => !ids.has(id))] : fresh;
    if (!previousTail) state.activityCursor = activity.value?.nextCursor ?? null;
    renderActivity(activity.reason ? `读取活动失败：${activity.reason.message}` : offline);
  })().finally(() => {
    $("refresh-btn").disabled = false;
    refreshing = null;
  });
  return refreshing;
}

async function runAction(button, failure, action, refresh = true) {
  if (busy) return;
  busy = true;
  button.disabled = true;
  try {
    const message = await action();
    if (message) toast(message);
    if (refresh) {
      await refreshing;
      await refreshAll(button.id === "policy-save");
    }
  } catch (error) {
    toast(`${failure}：${error?.message || error}`, "error");
  } finally {
    button.disabled = false;
    busy = false;
    if (client.IS_DESKTOP) renderDesktop();
  }
}

function checkDesktop(result) {
  if (!result?.ok) throw new Error(result?.error || "桌面操作未完成。");
  return result;
}

let theme = "auto";
try { theme = localStorage.getItem("gemini_bridge_theme"); } catch {}
setTheme(THEMES.includes(theme) ? theme : (theme = "auto"));
$("theme-toggle").addEventListener("click", () => setTheme(theme = THEMES[(THEMES.indexOf(theme) + 1) % THEMES.length]));
$("refresh-btn").addEventListener("click", () => refreshAll(true));
$("pending-callout").addEventListener("click", () => setActiveTab("approvals", true));
for (const [index, name] of TABS.entries()) {
  const button = $(`tab-${name}`);
  button.addEventListener("click", () => setActiveTab(name));
  button.addEventListener("keydown", (event) => {
    const targets = { ArrowRight: (index + 1) % TABS.length, ArrowLeft: (index + TABS.length - 1) % TABS.length, Home: 0, End: TABS.length - 1 };
    if (!Object.hasOwn(targets, event.key)) return;
    event.preventDefault();
    setActiveTab(TABS[targets[event.key]], true);
  });
}

$("workspace-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!state.ready) return toast("本机权限服务未就绪，无法登记目录。", "error");
  runAction($("workspace-add"), "登记目录失败", async () => {
    const path = $("workspace-path").value.trim();
    if (!path) throw new Error("请输入本机目录的完整路径。");
    await client.addWorkspace(path);
    $("workspace-path").value = "";
    return "已登记本机目录。";
  });
});
$("policy-connection").addEventListener("change", () => syncPolicy(true));
$("policy-project").addEventListener("change", () => syncPolicy(true));
$("policy-form").addEventListener("submit", (event) => {
  event.preventDefault();
  if (!state.ready) return toast("本机权限服务未就绪，无法保存策略。", "error");
  runAction($("policy-save"), "保存策略失败", async () => {
    await client.saveProjectPolicy($("policy-project").value, {
      connectionId: $("policy-connection").value, read: $("policy-read").value, write: $("policy-write").value,
    }, state.policyRevision);
    return "已保存读写策略。";
  });
});

if (client.IS_DESKTOP) {
  $("desktop-service-start").addEventListener("click", (event) => runAction(event.currentTarget, "启动服务失败", async () => {
    checkDesktop(await client.startDesktopService());
    return "已请求启动服务。";
  }));
  $("desktop-service-stop").addEventListener("click", (event) => runAction(event.currentTarget, "停止服务失败", async () => {
    checkDesktop(await client.stopDesktopService());
    return "已请求停止服务。";
  }));
  $("pin-toggle").addEventListener("click", (event) => runAction(event.currentTarget, "切换置顶失败", async () => {
    const result = checkDesktop(await client.setAlwaysOnTop(!state.desktop?.alwaysOnTop));
    return result.alwaysOnTop ? "已开启窗口置顶。" : "已取消窗口置顶。";
  }));
  $("desktop-add-folder").addEventListener("click", (event) => runAction(event.currentTarget, "登记目录失败", async () => {
    const result = await client.pickFolderAndAdd();
    if (result?.cancelled) return "已取消选择目录，未登记。";
    checkDesktop(result);
    return "已登记本机目录。";
  }));
  $("desktop-pair-form").addEventListener("submit", (event) => {
    event.preventDefault();
    runAction($("desktop-pair-submit"), "批准配对失败", async () => {
      const input = $("desktop-pair-input");
      if (!input.value.trim()) throw new Error("请填写配对码或确认页链接。");
      const result = checkDesktop(await client.approveLink(input.value.trim()));
      input.value = "";
      return result.message || "已批准 OAuth 配对。";
    });
  });
  globalThis.__geminiBridgeDesktopFocusApprovals = () => {
    setActiveTab("approvals");
    refreshAll();
  };
}

refreshAll(true);
setInterval(() => {
  if (!busy && !refreshing && (client.IS_DESKTOP || !document.hidden)) refreshAll();
}, client.IS_DESKTOP ? 1800 : 3000);
