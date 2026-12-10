// 跨浏览器 MV3 后台代理（Firefox background.scripts 与 Chrome/Edge service_worker 通用）
// 只接受本扩展侧栏的固定操作，不转发原始消息。

import {
  addWorkspace,
  removeWorkspace,
  decideApproval,
  getDashboard,
  listActivity,
  listApprovals,
  saveProjectPolicy,
} from "./api.js";

const ext = globalThis.browser ?? globalThis.chrome;
const CHANNEL = "gemini-bridge-v1";

// Chrome / Edge：点击工具栏扩展图标时直接打开侧栏面板
try {
  ext?.sidePanel?.setPanelBehavior?.({ openPanelOnActionClick: true })?.catch?.(() => {});
} catch {}

function isAllowedSender(sender) {
  return sender?.id === ext.runtime.id && sender.url === ext.runtime.getURL("index.html");
}

async function handleOperation(message) {
  const op = message?.op;
  switch (op) {
    case "dashboard.get":
      return getDashboard();
    case "projects.add":
      return addWorkspace(message.path);
    case "projects.remove":
      return removeWorkspace(message.projectId);
    case "policy.save":
      return saveProjectPolicy(message.projectId, message.policy, message.revision);
    case "approvals.list":
      return listApprovals();
    case "approvals.decide":
      return decideApproval(message.id, message.decision);
    case "activity.list":
      return listActivity(message.cursor ?? null);
    default:
      throw Object.assign(new Error(`未知操作：${String(op)}`), { code: "unsupported" });
  }
}

ext?.runtime?.onMessage?.addListener((message, sender, sendResponse) => {
  if (!message || message.channel !== CHANNEL) return false;
  if (!isAllowedSender(sender)) {
    sendResponse({
      ok: false,
      error: { code: "forbidden_origin", message: "仅允许本扩展侧栏发起本机操作。" },
    });
    return false;
  }

  handleOperation(message)
    .then((data) => sendResponse({ ok: true, data }))
    .catch((err) =>
      sendResponse({
        ok: false,
        error: {
          code: err?.code ?? "unknown",
          message: err?.message ?? String(err),
        },
      })
    );
  return true;
});
