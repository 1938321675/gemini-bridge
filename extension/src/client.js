// 浏览器侧栏只经扩展后台访问 Native Messaging；桌面界面保留既有本地调用。
import * as api from "./api.js";

export const IS_DESKTOP = api.isDesktopApp();
const runtime = (globalThis.browser ?? globalThis.chrome)?.runtime;

async function send(op, fields) {
  if (!runtime?.sendMessage) throw new Error("本机通信不可用，请在浏览器原生侧栏打开扩展。");
  let reply;
  try {
    reply = await runtime.sendMessage({ channel: "gemini-bridge-v1", op, ...fields });
  } catch {
    throw new Error("无法连接到扩展后台，请重新打开侧栏。");
  }
  if (!reply?.ok) {
    throw Object.assign(new Error(reply?.error?.message ?? "扩展后台未响应，请重新打开侧栏。"), {
      code: reply?.error?.code ?? "unavailable",
    });
  }
  return reply.data;
}

export const getDashboard = () => IS_DESKTOP ? api.getDashboard() : send("dashboard.get");
export const addWorkspace = (path) => IS_DESKTOP ? api.addWorkspace(path) : send("projects.add", { path });
export const removeWorkspace = (projectId) => IS_DESKTOP ? api.removeWorkspace(projectId) : send("projects.remove", { projectId });
export const saveProjectPolicy = (projectId, policy, revision) => IS_DESKTOP
  ? api.saveProjectPolicy(projectId, policy, revision)
  : send("policy.save", { projectId, policy, revision });
export const listApprovals = () => IS_DESKTOP ? api.listApprovals() : send("approvals.list");
export const decideApproval = (id, decision) => IS_DESKTOP ? api.decideApproval(id, decision) : send("approvals.decide", { id, decision });
export const listActivity = (cursor = null) => IS_DESKTOP ? api.listActivity(cursor) : send("activity.list", { cursor });

export { getDesktopInfo, approveLink, pickFolderAndAdd, setAlwaysOnTop, startDesktopService, stopDesktopService } from "./api.js";
