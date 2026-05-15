// Tiny REST helper. All routes are relative -- Vite (dev) or the same-origin
// container (prod) is responsible for delivering them to the FastAPI backend.

async function request(path, options = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
    ...options,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      detail = body.detail || JSON.stringify(body);
    } catch (_) {}
    throw new Error(`${res.status} ${detail}`);
  }
  if (res.status === 204) return null;
  return res.json();
}

export const api = {
  health: () => request("/api/health"),
  config: () => request("/api/config"),
  metrics: () => request("/api/metrics"),
  listTasks: () => request("/api/tasks"),
  submitTask: (description, project = "default", pipeline = null) =>
    request("/api/task", {
      method: "POST",
      body: JSON.stringify({ description, project, pipeline }),
    }),
  approve: (taskId, confirmation) =>
    request(`/api/approve/${encodeURIComponent(taskId)}`, {
      method: "POST",
      body: JSON.stringify({ action: "approve", confirmation }),
    }),
  reject: (taskId, reason) =>
    request(`/api/approve/${encodeURIComponent(taskId)}`, {
      method: "POST",
      body: JSON.stringify({ action: "reject", reason }),
    }),
  cancelTask: (taskId) =>
    request(`/api/cancel/${encodeURIComponent(taskId)}`, { method: "POST" }),
  cancelAll: () => request("/api/cancel-all", { method: "POST" }),
  flushMemory: () => request("/api/memory/flush", { method: "POST" }),
};
