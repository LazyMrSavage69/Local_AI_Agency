import { useEffect, useRef, useState } from "react";
import { useAppStore } from "../store/useAppStore.js";

// Center-dominant panel per Group D ops-focus layout. Auto-scroll defaults to
// ON (config: activity_feed_autoscroll), but the user can pause it by
// scrolling up; resuming is one click away.

const KIND_STYLES = {
  task_enqueued: "text-muted",
  task_started: "text-accent",
  agent_reasoning_chunk: "text-fg",
  agent_attempt_failed: "text-warn",
  agent_retry: "text-warn",
  agent_completed: "text-ok",
  task_completed: "text-ok",
  task_failed: "text-danger",
  task_needs_approval: "text-accent",
  task_approved: "text-ok",
  task_rejected: "text-danger",
  task_cancelled: "text-muted",
  workspace_change: "text-muted",
  workspace_tree: "text-muted",
  metrics_tick: "text-muted",
  system: "text-muted",
};

function formatPayload(event) {
  const p = event.payload || {};
  switch (event.kind) {
    case "task_enqueued":
      return `pipeline=[${(p.pipeline || []).join(" -> ")}] :: ${truncate(p.description, 120)}`;
    case "agent_reasoning_chunk":
      return truncate(p.content || p.chunk || p.text || "", 220);
    case "agent_attempt_failed":
      return `attempt ${p.attempt ?? "?"} failed: ${truncate(p.error || "", 160)}`;
    case "agent_retry":
      return `retrying (attempt ${p.attempt ?? "?"})`;
    case "agent_completed":
      return `status=${p.status || "?"}`;
    case "task_needs_approval":
      return `${p.destructive ? "[DESTRUCTIVE] " : ""}${truncate(p.reasoning || "", 200)}`;
    case "task_cancelled":
      return p.reason || "cancelled";
    case "task_failed":
      return truncate(p.error || p.reasoning || "", 200);
    case "workspace_change":
      return `${p.action || "change"} ${p.path || ""}${p.dry_run ? " [DRY RUN]" : ""}`;
    case "metrics_tick":
      return `cpu=${p.cpu_percent ?? "?"}% ram=${p.ram_used_gb ?? "?"}GB vram=${p.gpu_vram_used_mb ?? "n/a"}MB`;
    default:
      return truncate(JSON.stringify(p), 200);
  }
}

function truncate(text, max) {
  if (!text) return "";
  return text.length > max ? `${text.slice(0, max - 1)}...` : text;
}

function formatTime(iso) {
  if (!iso) return "--:--:--";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString("en-GB", { hour12: false });
}

export default function ActivityFeed() {
  const events = useAppStore((s) => s.events);
  const config = useAppStore((s) => s.config);
  const wsStatus = useAppStore((s) => s.wsStatus);

  const containerRef = useRef(null);
  const [autoScroll, setAutoScroll] = useState(true);
  const [filter, setFilter] = useState("");

  // Apply config preference once it arrives.
  useEffect(() => {
    if (config && typeof config.activity_feed_autoscroll === "boolean") {
      setAutoScroll(config.activity_feed_autoscroll);
    }
  }, [config]);

  // Scroll on new events when auto-scroll is on.
  useEffect(() => {
    if (!autoScroll || !containerRef.current) return;
    const el = containerRef.current;
    el.scrollTop = el.scrollHeight;
  }, [events, autoScroll]);

  // If the user scrolls up, pause auto-scroll. If they scroll back to the
  // bottom, resume it. This matches the rule "auto-scroll on, pause when
  // user takes manual control" from Group D.
  const onScroll = () => {
    const el = containerRef.current;
    if (!el) return;
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
    if (atBottom && !autoScroll) setAutoScroll(true);
    if (!atBottom && autoScroll) setAutoScroll(false);
  };

  const visible = filter
    ? events.filter((e) => e.kind.includes(filter) || (e.agent_id || "").includes(filter))
    : events;

  return (
    <section className="panel flex-1 min-h-0">
      <header className="panel-header">
        <div className="flex items-center gap-3">
          <span className="panel-title">Activity Feed</span>
          <span className="pill bg-panel-2 text-muted">
            {events.length} event{events.length === 1 ? "" : "s"}
          </span>
          <WsPill status={wsStatus} />
        </div>
        <div className="flex items-center gap-2">
          <input
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            placeholder="filter kind/agent"
            className="input w-40"
          />
          <button
            onClick={() => setAutoScroll((v) => !v)}
            className={`btn ${autoScroll ? "btn-accent" : "btn-ghost"}`}
            title="toggle auto-scroll"
          >
            {autoScroll ? "auto on" : "auto off"}
          </button>
        </div>
      </header>
      <div
        ref={containerRef}
        onScroll={onScroll}
        className="flex-1 overflow-auto px-3 py-2 text-xs leading-relaxed"
      >
        {visible.length === 0 ? (
          <div className="text-muted py-12 text-center">
            no events yet — submit a task to start the pipeline
          </div>
        ) : (
          visible.map((event) => (
            <div key={event.event_id} className="grid grid-cols-[80px_140px_120px_1fr] gap-3 py-1 border-b border-border/40 last:border-b-0">
              <span className="text-muted">{formatTime(event.timestamp)}</span>
              <span className={KIND_STYLES[event.kind] || "text-fg"}>{event.kind}</span>
              <span className="text-muted truncate">
                {event.agent_id || (event.task_id ? event.task_id.slice(0, 8) : "—")}
              </span>
              <span className="text-fg whitespace-pre-wrap break-words">
                {formatPayload(event)}
              </span>
            </div>
          ))
        )}
      </div>
    </section>
  );
}

function WsPill({ status }) {
  const map = {
    connected: "bg-ok/20 text-ok",
    connecting: "bg-warn/20 text-warn",
    disconnected: "bg-danger/20 text-danger",
    error: "bg-danger/20 text-danger",
  };
  return <span className={`pill ${map[status] || "bg-panel-2 text-muted"}`}>ws: {status}</span>;
}
