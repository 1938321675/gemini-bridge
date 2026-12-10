export function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = String(v);
    else if (k.startsWith("data-")) node.setAttribute(k, String(v));
    else if (k === "disabled" || k === "hidden" || k === "open") node[k] = Boolean(v);
    else node.setAttribute(k, String(v));
  }
  const list = Array.isArray(children) ? children : [children];
  for (const child of list) {
    if (child === undefined || child === null || child === false) continue;
    node.append(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

const STATUS_LABELS = {
  pending: "等待确认", approved: "已批准", running: "执行中", succeeded: "已完成",
  failed: "执行失败", denied: "已拒绝（未执行）", cancelled: "已取消（未执行）", interrupted: "已中断",
  expired: "已过期", stale: "已失效", blocked: "已拦截",
};

const ACTION_LABELS = {
  read_file: "读取文件", read_project_files: "批量读取文件", list_directory: "浏览目录",
  search_files: "搜索文件", write_file: "写入文件", write_project_files: "批量写入文件",
  apply_patch: "应用补丁", patch_project_files: "批量应用补丁", "policy.save": "保存读写策略",
};

const TEXT_WRITE_ACTIONS = new Set(["write_file", "write_project_files", "apply_patch", "patch_project_files"]);

function formatAction(action) {
  return (Object.hasOwn(ACTION_LABELS, action) && ACTION_LABELS[action]) || action || "未知操作";
}

function statusTag(status) {
  const tone = status === "denied" || status === "failed" ? "deny" : status === "approved" || status === "succeeded" ? "allow" : "neutral";
  return el("span", { class: "tag", "data-tone": tone, text: Object.hasOwn(STATUS_LABELS, status) ? STATUS_LABELS[status] : status });
}

function button(text, action, css = "btn", disabled = false) {
  const btn = el("button", { class: css, text, type: "button", disabled });
  btn.addEventListener("click", action);
  return btn;
}

export function renderDiff(diff) {
  return el("details", { class: "diff-wrap" }, [
    el("summary", { class: "diff-header", text: "查看完整改动对比" }),
    el("pre", { class: "diff-body", text: diff, tabindex: "0", "aria-label": "完整文本改动对比" }),
  ]);
}

export function renderApprovalsPanel(container, items, error, onDecide) {
  if (error || !items.length) {
    container.replaceChildren(el("p", { class: "empty-box", text: error || "暂无审批记录。" }));
    return;
  }
  container.replaceChildren(...items.map((item) => {
    const status = item.status ?? "pending";
    const detail = item.detail;
    const context = [item.source, item.projectId].filter(Boolean).join(" · ");
    const diff = typeof item.diff === "string" && item.diff.trim() ? renderDiff(item.diff) : null;
    const pending = status === "pending" && item.id;
    const missingDiff = TEXT_WRITE_ACTIONS.has(item.action) && !diff;
    let reviewed = !diff;
    const allow = pending && !missingDiff ? button("仅本次批准", (event) => {
      if (reviewed) onDecide(item.id, "allow_once", event.currentTarget);
    }, "btn btn-primary", !reviewed) : null;
    if (diff && allow) {
      diff.addEventListener("toggle", () => {
        if (reviewed || !diff.open) return;
        reviewed = true;
        allow.disabled = false;
      });
    }
    return el("article", { class: "card approval-card" }, [
      el("div", { class: "project-head" }, [el("strong", { text: formatAction(item.action) }), statusTag(status)]),
      context ? el("p", { class: "section-sub", text: context }) : null,
      item.targets?.length ? el("p", { class: "approval-detail mono", text: item.targets.join("\n") }) : null,
      detail ? el("p", { class: "approval-detail", text: typeof detail === "string" ? detail : JSON.stringify(detail, null, 2) }) : null,
      diff,
      pending && (missingDiff || diff) ? el("p", { class: "section-sub", text: missingDiff
        ? "未收到文本改动对比，无法批准，只能拒绝本次请求。"
        : "请先展开并核对改动对比，再批准本次请求。" }) : null,
      pending ? el("div", { class: "btn-group" }, [
        button("仅本次拒绝", (event) => onDecide(item.id, "deny_once", event.currentTarget), "btn btn-danger"),
        allow,
      ]) : null,
    ]);
  }));
}

export function renderWorkspaceList(container, projects, canRemove, onRemove) {
  container.replaceChildren(...(projects.length ? projects.map((project) => {
    const confirm = el("details", { class: "workspace-remove" }, [
      el("summary", { text: "注销白名单" }),
      el("p", { class: "section-sub", text: "注销后不再授权访问此目录，不会删除本机文件。" }),
    ]);
    confirm.append(el("div", { class: "btn-group" }, [
      button("取消", () => { confirm.open = false; }),
      button("确认注销", (event) => onRemove(project.id, event.currentTarget), "btn btn-danger"),
    ]));
    return el("article", { class: "card project-item" }, [
      el("strong", { text: project.id }),
      el("p", { class: "project-path mono", text: project.path }),
      canRemove ? confirm : null,
    ]);
  }) : [el("p", { class: "empty-box", text: "还没有登记目录。" })]));
}

export function renderActivityPanel(container, items, error, nextCursor, onMore) {
  container.replaceChildren(...items.map((item) => el("article", { class: "card activity-item" }, [
    el("div", { class: "project-head" }, [el("strong", { text: formatAction(item.action) }), statusTag(item.status)]),
    el("p", { class: "section-sub", text: item.summary }),
    item.createdAt ? el("time", { class: "section-sub", text: new Date(item.createdAt).toLocaleString() }) : null,
  ])));
  if (error || !items.length) container.append(el("p", { class: "empty-box", text: error || "暂无活动记录。" }));
  if (nextCursor) container.append(button("查看更多活动", (event) => onMore(event.currentTarget)));
}
