import { useMemo, useState } from "react";
import { useAppStore } from "../store/useAppStore.js";

const STATUS_STYLES = {
  pending: "bg-panel-2 text-muted",
  running: "bg-accent/20 text-accent",
  needs_approval: "bg-warn/30 text-warn",
  approved: "bg-ok/20 text-ok",
  rejected: "bg-danger/20 text-danger",
  cancelled: "bg-muted/30 text-muted",
  completed: "bg-ok/20 text-ok",
  failed: "bg-danger/20 text-danger",
};

const ACTIVE_STATUSES = new Set(["pending", "running", "needs_approval", "approved"]);

export default function TaskQueue() {
  const tasks = useAppStore((s) => s.tasks);
  const submit = useAppStore((s) => s.submitTask);
  const cancelTask = useAppStore((s) => s.cancelTask);
  const cancelAll = useAppStore((s) => s.cancelAll);
  const metrics = useAppStore((s) => s.metrics);

  const [description, setDescription] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [stoppingAll, setStoppingAll] = useState(false);

  const activeCount = useMemo(
    () => Object.values(tasks).filter((t) => ACTIVE_STATUSES.has(t.status)).length,
    [tasks],
  );

  const sorted = useMemo(() => {
    return Object.values(tasks).sort((a, b) => {
      // Active tasks first, then needs_approval, then by recency-ish (task_id is uuid).
      const rank = (s) => {
        if (s === "running") return 0;
        if (s === "needs_approval") return 1;
        if (s === "pending") return 2;
        if (s === "completed") return 3;
        return 4;
      };
      return rank(a.status) - rank(b.status);
    });
  }, [tasks]);

  const onSubmit = async (e) => {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await submit(description);
      setDescription("");
    } catch (err) {
      setError(err.message || String(err));
    } finally {
      setBusy(false);
    }
  };

  const onStopAll = async () => {
    if (stoppingAll) return;
    setStoppingAll(true);
    try {
      await cancelAll();
    } catch (err) {
      setError(err.message || String(err));
    } finally {
      setStoppingAll(false);
    }
  };

  return (
    <section className="panel">
      <header className="panel-header">
        <div className="flex items-center gap-2">
          <span className="panel-title">Task Queue</span>
          <span className="pill bg-panel-2 text-muted">depth {metrics.queue_depth ?? 0}</span>
        </div>
        <button
          onClick={onStopAll}
          disabled={stoppingAll || activeCount === 0}
          className="btn-danger"
          title="cancel running task and drain the queue"
        >
          {stoppingAll ? "stopping…" : `stop all${activeCount ? ` (${activeCount})` : ""}`}
        </button>
      </header>
      <form onSubmit={onSubmit} className="px-3 py-2 border-b border-border space-y-2">
        <textarea
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder="describe a task… e.g. add /todos endpoint with sqlite persistence"
          rows={2}
          className="input resize-none"
          disabled={busy}
        />
        <div className="flex items-center justify-between">
          {error ? <span className="text-xs text-danger">{error}</span> : <span />}
          <button type="submit" disabled={busy || !description.trim()} className="btn-accent">
            {busy ? "submitting…" : "submit"}
          </button>
        </div>
      </form>
      <div className="flex-1 overflow-auto text-xs">
        {sorted.length === 0 ? (
          <div className="text-muted py-8 text-center">no tasks yet</div>
        ) : (
          sorted.map((t) => <TaskRow key={t.task_id} task={t} onCancel={cancelTask} />)
        )}
      </div>
    </section>
  );
}

function TaskRow({ task, onCancel }) {
  const [busy, setBusy] = useState(false);
  const canCancel = ACTIVE_STATUSES.has(task.status);

  const onClick = async () => {
    if (busy) return;
    setBusy(true);
    try {
      await onCancel(task.task_id);
    } catch (_) {
      // server already reflects truth via WS; swallow.
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="px-3 py-2 border-b border-border/40 last:border-b-0">
      <div className="flex items-center justify-between gap-2">
        <span className="text-muted truncate">{task.task_id.slice(0, 8)}</span>
        <div className="flex items-center gap-2">
          <span className={`pill ${STATUS_STYLES[task.status] || "bg-panel-2 text-muted"}`}>
            {task.status}
          </span>
          {canCancel ? (
            <button
              onClick={onClick}
              disabled={busy}
              className="text-muted hover:text-danger disabled:opacity-40"
              title="cancel this task"
              aria-label="cancel task"
            >
              {busy ? "…" : "✕"}
            </button>
          ) : null}
        </div>
      </div>
      <div className="text-fg mt-1 whitespace-pre-wrap break-words">
        {truncate(task.description, 220)}
      </div>
      <div className="text-muted mt-1 text-[10px] uppercase tracking-wider">
        {(task.pipeline || []).map((step, i) => (
          <span key={i} className={task.current_agent === step ? "text-accent" : ""}>
            {i > 0 ? " → " : ""}
            {step}
          </span>
        ))}
      </div>
    </div>
  );
}

function truncate(s, max) {
  if (!s) return "";
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}
