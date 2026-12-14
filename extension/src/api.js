// 跨浏览器 Native Messaging v1 + 独立桌面伴侣同进程桥接客户端
// 兼容 Firefox browser.*、Chrome / Edge / Brave chrome.* 以及 pywebview 桌面伴侣

export const HOST = "com.geminibridge.host";

export function isDesktopApp() {
  try {
    const proto = globalThis.location?.protocol ?? "";
    if (proto === "moz-extension:" || proto === "chrome-extension:") return false;
    if (globalThis.__GEMINI_BRIDGE_DESKTOP__ === true) return true;
    if (typeof globalThis.pywebview?.api?.dispatch === "function") return true;
    const search = globalThis.location?.search ?? "";
    return globalThis.location?.hostname === "127.0.0.1" && new URLSearchParams(search).get("desktop") === "1";
  } catch {
    return false;
  }
}

function waitForDesktopApi(timeoutMs = 5000) {
  if (typeof globalThis.pywebview?.api?.dispatch === "function") {
    return Promise.resolve(globalThis.pywebview.api);
  }
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = (ok, val) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      globalThis.removeEventListener?.("pywebviewready", onReady);
      if (ok) resolve(val);
      else reject(val);
    };
    const onReady = () => {
      if (typeof globalThis.pywebview?.api?.dispatch === "function") {
        finish(true, globalThis.pywebview.api);
      }
    };
    const timer = setTimeout(() => {
      if (typeof globalThis.pywebview?.api?.dispatch === "function") {
        finish(true, globalThis.pywebview.api);
      } else {
        finish(
          false,
          Object.assign(new Error("桌面伴侣桥接尚未就绪，请稍后刷新重试。"), {
            code: "desktop_not_ready",
          })
        );
      }
    }, timeoutMs);
    globalThis.addEventListener?.("pywebviewready", onReady, { once: true });
  });
}

function classifyNativeError(rawMessage) {
  const text = String(rawMessage ?? "");
  const lower = text.toLowerCase();
  if (
    lower.includes("specified native messaging host not found") ||
    lower.includes("no such native application") ||
    lower.includes("access to the specified native messaging host is forbidden")
  ) {
    return {
      code: "host_not_installed",
      message: "未检测到本机 Gemini Bridge 通信助手（请先运行安装脚本并注册当前浏览器）。",
    };
  }
  return {
    code: "native_disconnected",
    message: text ? `无法连接到本机 Gemini Bridge 助手：${text}` : "无法连接到本机 Gemini Bridge 助手。",
  };
}

async function sendNativeRaw(host, payload) {
  if (isDesktopApp()) {
    const api = await waitForDesktopApi();
    return api.dispatch(payload);
  }
  if (globalThis.browser?.runtime?.sendNativeMessage) {
    return globalThis.browser.runtime.sendNativeMessage(host, payload).catch((err) => {
      const info = classifyNativeError(err?.message ?? err);
      throw Object.assign(new Error(info.message), { code: info.code });
    });
  }
  if (globalThis.chrome?.runtime?.sendNativeMessage) {
    return new Promise((resolve, reject) => {
      try {
        globalThis.chrome.runtime.sendNativeMessage(host, payload, (reply) => {
          const lastErr = globalThis.chrome.runtime.lastError;
          if (lastErr) {
            const info = classifyNativeError(lastErr.message);
            reject(Object.assign(new Error(info.message), { code: info.code }));
            return;
          }
          resolve(reply);
        });
      } catch (err) {
        const info = classifyNativeError(err?.message ?? err);
        reject(Object.assign(new Error(info.message), { code: info.code }));
      }
    });
  }
  return Promise.reject(
    Object.assign(new Error("当前浏览器环境未提供本机通信接口（nativeMessaging）。"), {
      code: "unavailable",
    })
  );
}

async function request(op, fields = {}) {
  const reply = await sendNativeRaw(HOST, { v: 1, op, ...fields });
  if (reply?.v !== 1 || reply.ok !== true) {
    throw Object.assign(new Error(reply?.error?.message ?? "本机消息协议不匹配"), {
      code: reply?.error?.code ?? "protocol",
    });
  }
  return reply.data;
}

export const getDashboard = () => request("dashboard.get");

export async function saveProjectPolicy(projectId, policy, revision) {
  const { connectionId, read, write } = policy ?? {};
  if (typeof connectionId !== "string" || !connectionId || !["allow", "ask", "deny"].includes(read) || !["allow", "ask", "deny"].includes(write)) {
    throw Object.assign(new Error("无效的读写权限。"), { code: "invalid_policy" });
  }
  return request("policy.save", { projectId, policy: { connectionId, read, write }, revision });
}

export async function listApprovals() {
  const items = [];
  let cursor = null;
  do {
    const page = await request("approvals.list", cursor ? { cursor } : {});
    items.push(...(page?.items ?? []));
    cursor = page?.nextCursor ?? null;
  } while (cursor);
  return { items };
}

export async function decideApproval(id, decision) {
  if (decision !== "allow_once" && decision !== "deny_once") {
    throw Object.assign(new Error("审批只能批准本次或拒绝本次。"), { code: "invalid_decision" });
  }
  return request("approvals.decide", { id, decision });
}

export const listActivity = (cursor = null) => request("activity.list", { cursor });

export const addWorkspace = (path) => request("projects.add", { path });

export async function removeWorkspace(projectId) {
  const pid = String(projectId ?? "").trim();
  if (isDesktopApp()) {
    const api = await waitForDesktopApi();
    if (typeof api.remove_project === "function") {
      const reply = await api.remove_project(pid);
      if (!reply?.ok) {
        throw Object.assign(new Error(reply?.error || "移除工作区失败。"), {
          code: reply?.code || "remove_failed",
        });
      }
      return reply;
    }
  }
  return request("projects.remove", { projectId: pid });
}

// 以下为独立桌面伴侣专属桥接调用（浏览器扩展环境不使用）
export async function getDesktopInfo() {
  const api = await waitForDesktopApi();
  return api.get_desktop_info();
}

export async function approveLink(rawCode) {
  const api = await waitForDesktopApi();
  return api.approve_link(String(rawCode ?? ""));
}

export async function pickFolderAndAdd() {
  const api = await waitForDesktopApi();
  return api.pick_folder_and_add();
}

export async function setAlwaysOnTop(enabled) {
  const api = await waitForDesktopApi();
  return api.set_always_on_top(Boolean(enabled));
}

export async function startDesktopService() {
  const api = await waitForDesktopApi();
  return api.start_service();
}

export async function stopDesktopService() {
  const api = await waitForDesktopApi();
  return api.stop_service();
}
