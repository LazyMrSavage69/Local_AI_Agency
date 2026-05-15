import { useState } from "react";
import { useAppStore } from "../store/useAppStore.js";

// Group D approval rule: safe approvals = single click, destructive
// approvals require the user to type "yes" (or the task_id) before the
// approve button unlocks. The destructive flag is server-authoritative —
// it arrives on the task_needs_approval event.

export default function ApprovalPanel() {
  const approvals = useAppStore((s) => s.approvals);
  const config = useAppStore((s) => s.config);

  const entries = Object.entries(approvals);
  return (
    <section className="panel">
      <header className="panel-header">
        <span className="panel-title">Approvals</span>
        <span className="pill bg-panel-2 text-muted">
          {entries.length} pending
        </span>
      </header>
      <div className="flex-1 overflow-auto px-3 py-2 text-xs space-y-3">
        {entries.length === 0 ? (
          <div className="text-muted text-center py-6">nothing waiting</div>
        ) : (
          entries.map(([taskId, info]) => (
            <ApprovalCard
              key={taskId}
              taskId={taskId}
              info={info}
              requireTyped={
                info.destructive && (config?.approval_destructive_requires_typed ?? true)
              }
            />
          ))
        )}
      </div>
    </section>
  );
}

function ApprovalCard({ taskId, info, requireTyped }) {
  const approve = useAppStore((s) => s.approveTask);
  const reject = useAppStore((s) => s.rejectTask);
  const [confirmation, setConfirmation] = useState("");
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);

  const expected = new Set(["yes", taskId.toLowerCase()]);
  const canApprove = !requireTyped || expected.has(confirmation.trim().toLowerCase());

  const onApprove = async () => {
    setBusy(true);
    setError(null);
    try {
      await approve(taskId, requireTyped ? confirmation.trim() : undefined);
    } catch (err) {
      setError(err.message || String(err));
    } finally {
      setBusy(false);
    }
  };

  const onReject = async () => {
    setBusy(true);
    setError(null);
    try {
      await reject(taskId, reason || "rejected by operator");
    } catch (err) {
      setError(err.message || String(err));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className={`border rounded p-2 ${info.destructive ? "border-danger/60" : "border-border"}`}>
      <div className="flex items-center justify-between">
        <span className="text-muted">{taskId.slice(0, 8)}</span>
        <span className={`pill ${info.destructive ? "bg-danger/20 text-danger" : "bg-warn/20 text-warn"}`}>
          {info.destructive ? "destructive" : "needs approval"}
        </span>
      </div>
      <div className="text-fg mt-1 text-[11px]">agent: {info.agent_id || "?"}</div>
      {info.reasoning ? (
        <pre className="text-fg mt-2 whitespace-pre-wrap break-words bg-panel-2 p-2 rounded max-h-40 overflow-auto">
          {info.reasoning}
        </pre>
      ) : null}
      {info.artifacts && Object.keys(info.artifacts).length > 0 ? (
        <details className="mt-2">
          <summary className="text-muted cursor-pointer">artifacts</summary>
          <pre className="text-fg mt-1 whitespace-pre-wrap break-words bg-panel-2 p-2 rounded max-h-40 overflow-auto">
            {JSON.stringify(info.artifacts, null, 2)}
          </pre>
        </details>
      ) : null}

      {requireTyped ? (
        <div className="mt-2">
          <label className="text-[10px] text-muted uppercase tracking-wider">
            type "yes" or the task id to approve
          </label>
          <input
            value={confirmation}
            onChange={(e) => setConfirmation(e.target.value)}
            placeholder="confirmation required"
            className="input mt-1"
            disabled={busy}
          />
        </div>
      ) : null}
      <div className="mt-2">
        <input
          value={reason}
          onChange={(e) => setReason(e.target.value)}
          placeholder="rejection reason (optional)"
          className="input"
          disabled={busy}
        />
      </div>
      {error ? <div className="text-danger text-[11px] mt-1">{error}</div> : null}
      <div className="flex items-center justify-end gap-2 mt-2">
        <button onClick={onReject} disabled={busy} className="btn-danger">
          reject
        </button>
        <button onClick={onApprove} disabled={busy || !canApprove} className="btn-accent">
          approve
        </button>
      </div>
    </div>
  );
}
