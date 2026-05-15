import { useEffect } from "react";
import ActivityFeed from "./components/ActivityFeed.jsx";
import ApprovalPanel from "./components/ApprovalPanel.jsx";
import MetricsRail from "./components/MetricsRail.jsx";
import TaskQueue from "./components/TaskQueue.jsx";
import WorkspaceTree from "./components/WorkspaceTree.jsx";
import { connectEventStream } from "./lib/ws.js";
import { useAppStore } from "./store/useAppStore.js";

// Group D layout: ops-focus.
//   ┌──────┬───────────────────────────┬──────────┐
//   │      │                           │ Approvals│
//   │ Sys  │       Activity Feed       ├──────────┤
//   │ Rail │     (center dominant)     │ Workspace│
//   │      ├───────────────────────────┴──────────┤
//   │      │            Task Queue                │
//   └──────┴──────────────────────────────────────┘

export default function App() {
  const bootstrap = useAppStore((s) => s.bootstrap);
  const refreshMetrics = useAppStore((s) => s.refreshMetrics);
  const ingestEvent = useAppStore((s) => s.ingestEvent);
  const setWsStatus = useAppStore((s) => s.setWsStatus);

  // One-shot REST bootstrap so panels render with a populated state before
  // the WebSocket starts streaming live updates.
  useEffect(() => {
    bootstrap();
  }, [bootstrap]);

  // Live event stream + 2s metrics polling (per Phase 0 metrics cadence).
  useEffect(() => {
    const stop = connectEventStream({
      onEvent: ingestEvent,
      onStatus: setWsStatus,
    });
    refreshMetrics();
    const id = setInterval(refreshMetrics, 2000);
    return () => {
      stop();
      clearInterval(id);
    };
  }, [ingestEvent, refreshMetrics, setWsStatus]);

  return (
    <div className="h-full flex flex-col">
      <Header />
      <main className="flex-1 min-h-0 grid grid-cols-[16rem_minmax(0,1fr)_22rem] gap-3 p-3">
        <MetricsRail />
        <div className="flex flex-col gap-3 min-h-0">
          <ActivityFeed />
          <div className="h-56 shrink-0">
            <TaskQueue />
          </div>
        </div>
        <div className="flex flex-col gap-3 min-h-0">
          <ApprovalPanel />
          <div className="h-72 shrink-0">
            <WorkspaceTree />
          </div>
        </div>
      </main>
    </div>
  );
}

function Header() {
  const config = useAppStore((s) => s.config);
  const wsStatus = useAppStore((s) => s.wsStatus);
  return (
    <header className="flex items-center justify-between px-4 py-2 border-b border-border bg-panel">
      <div className="flex items-center gap-3">
        <span className="text-accent font-bold tracking-widest">AGENTFORGE</span>
        <span className="text-muted text-xs">autonomous multi-agent ops console</span>
      </div>
      <div className="flex items-center gap-3 text-[10px] uppercase tracking-wider text-muted">
        <span>pipeline: {(config?.default_pipeline || []).join(" → ") || "—"}</span>
        <span className={`pill ${wsStatus === "connected" ? "bg-ok/20 text-ok" : "bg-warn/20 text-warn"}`}>
          {wsStatus}
        </span>
      </div>
    </header>
  );
}
