// Single Zustand store. The frontend is read-mostly: events stream in, panels
// re-render. Mutations (submitTask, approve, reject) call the REST API and
// then wait for the corresponding event to update local state.

import { create } from "zustand";
import { api } from "../lib/api.js";

const MAX_FEED = 500;

const initialMetrics = {
  cpu_percent: 0,
  ram_used_gb: 0,
  ram_total_gb: 16,
  gpu_vram_used_mb: null,
  gpu_vram_total_mb: null,
  active_agent: null,
  queue_depth: 0,
  dry_run: false,
};

export const useAppStore = create((set, get) => ({
  // Connection + config
  wsStatus: "connecting",
  config: null,
  health: null,

  // Streamed state
  events: [],
  tasks: {}, // task_id -> task record (sourced from REST + patched by events)
  approvals: {}, // task_id -> { destructive, reasoning, artifacts, agent_id }
  workspaceTree: null,
  metrics: initialMetrics,

  // Actions ---------------------------------------------------------------

  setWsStatus: (status) => set({ wsStatus: status }),

  bootstrap: async () => {
    try {
      const [config, health, tasks] = await Promise.all([
        api.config(),
        api.health(),
        api.listTasks(),
      ]);
      const indexed = {};
      for (const t of tasks.tasks || []) indexed[t.task_id] = t;
      set({ config, health, tasks: indexed });
    } catch (err) {
      // eslint-disable-next-line no-console
      console.warn("bootstrap_failed", err);
    }
  },

  refreshMetrics: async () => {
    try {
      const m = await api.metrics();
      set({ metrics: m });
    } catch (_) {
      // Metrics polling failure is non-fatal; keep last value.
    }
  },

  submitTask: async (description, project = "default") => {
    const trimmed = (description || "").trim();
    if (!trimmed) throw new Error("description required");
    return api.submitTask(trimmed, project);
  },

  approveTask: async (taskId, confirmation) => {
    await api.approve(taskId, confirmation);
    set((state) => {
      const next = { ...state.approvals };
      delete next[taskId];
      return { approvals: next };
    });
  },

  rejectTask: async (taskId, reason) => {
    await api.reject(taskId, reason);
    set((state) => {
      const next = { ...state.approvals };
      delete next[taskId];
      return { approvals: next };
    });
  },

  cancelTask: async (taskId) => {
    await api.cancelTask(taskId);
  },

  cancelAll: async () => {
    return api.cancelAll();
  },

  flushMemory: async () => {
    await api.flushMemory();
  },

  // Event ingestion -------------------------------------------------------
  ingestEvent: (event) => {
    const state = get();
    const events = [...state.events, event];
    if (events.length > MAX_FEED) events.splice(0, events.length - MAX_FEED);

    const updates = { events };
    const tasksPatch = patchTasks(state.tasks, event);
    if (tasksPatch) updates.tasks = tasksPatch;

    if (event.kind === "workspace_tree" && event.payload?.tree) {
      updates.workspaceTree = event.payload.tree;
    }

    if (event.kind === "task_needs_approval") {
      updates.approvals = {
        ...state.approvals,
        [event.task_id]: {
          agent_id: event.agent_id,
          reasoning: event.payload?.reasoning,
          artifacts: event.payload?.artifacts || {},
          destructive: !!event.payload?.destructive,
          received_at: event.timestamp,
        },
      };
    }
    if (
      event.kind === "task_approved" ||
      event.kind === "task_rejected" ||
      event.kind === "task_cancelled"
    ) {
      const next = { ...state.approvals };
      delete next[event.task_id];
      updates.approvals = next;
    }

    if (event.kind === "metrics_tick" && event.payload) {
      updates.metrics = { ...state.metrics, ...event.payload };
    }

    set(updates);
  },
}));

// Pure helper kept outside the store for readability.
function patchTasks(tasks, event) {
  if (!event.task_id) return null;
  const existing = tasks[event.task_id] || {
    task_id: event.task_id,
    project: event.payload?.project || "default",
    description: event.payload?.description || "",
    pipeline: event.payload?.pipeline || [],
    status: "pending",
    outputs: [],
    current_agent: null,
  };
  let updated = { ...existing };

  switch (event.kind) {
    case "task_enqueued":
      updated.status = "pending";
      if (event.payload?.description) updated.description = event.payload.description;
      if (event.payload?.pipeline) updated.pipeline = event.payload.pipeline;
      if (event.payload?.project) updated.project = event.payload.project;
      break;
    case "task_started":
      updated.status = "running";
      break;
    case "agent_completed":
      updated.current_agent = event.agent_id || updated.current_agent;
      break;
    case "task_needs_approval":
      updated.status = "needs_approval";
      updated.current_agent = event.agent_id || updated.current_agent;
      break;
    case "task_approved":
      updated.status = "running";
      break;
    case "task_rejected":
      updated.status = "rejected";
      break;
    case "task_cancelled":
      updated.status = "cancelled";
      updated.current_agent = null;
      break;
    case "task_completed":
      updated.status = "completed";
      updated.current_agent = null;
      break;
    case "task_failed":
      updated.status = "failed";
      break;
    default:
      return null;
  }
  return { ...tasks, [event.task_id]: updated };
}
