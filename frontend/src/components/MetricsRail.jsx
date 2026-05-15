import { useAppStore } from "../store/useAppStore.js";

// Left rail per Group D ops-focus layout. CPU/RAM/VRAM bars + active agent
// indicator. VRAM bar turns amber/red over 80% (CLAUDE.md hardware budget on
// the RTX 2050: 4GB total, want headroom for Ollama).

export default function MetricsRail() {
  const metrics = useAppStore((s) => s.metrics);
  const config = useAppStore((s) => s.config);
  const flush = useAppStore((s) => s.flushMemory);
  const health = useAppStore((s) => s.health);

  const ramPct = pct(metrics.ram_used_gb, metrics.ram_total_gb);
  const vramPct = pct(metrics.gpu_vram_used_mb, metrics.gpu_vram_total_mb);
  const vramTone = vramPct == null ? "muted" : vramPct >= 90 ? "danger" : vramPct >= 80 ? "warn" : "ok";

  return (
    <aside className="panel w-64 shrink-0">
      <header className="panel-header">
        <span className="panel-title">System</span>
        {metrics.dry_run ? <span className="pill bg-warn/20 text-warn">dry-run</span> : null}
      </header>
      <div className="px-3 py-2 space-y-3 text-xs">
        <Row label="active" value={metrics.active_agent || "idle"} highlight={!!metrics.active_agent} />
        <Row label="queue" value={String(metrics.queue_depth ?? 0)} />
        <Bar label="cpu" pct={metrics.cpu_percent} suffix="%" tone={tone(metrics.cpu_percent, 70, 90)} />
        <Bar
          label="ram"
          pct={ramPct}
          suffix={`${metrics.ram_used_gb?.toFixed?.(1) ?? "?"}/${metrics.ram_total_gb?.toFixed?.(1) ?? "?"}GB`}
          tone={tone(ramPct, 70, 88)}
        />
        <Bar
          label="vram"
          pct={vramPct}
          suffix={
            metrics.gpu_vram_total_mb
              ? `${metrics.gpu_vram_used_mb}/${metrics.gpu_vram_total_mb}MB`
              : "n/a"
          }
          tone={vramTone}
        />
        {vramPct != null && vramPct >= 80 ? (
          <div className="text-warn text-[10px] leading-snug">
            VRAM &gt; 80%. Consider unloading idle Ollama models.
          </div>
        ) : null}
      </div>

      <div className="px-3 py-2 border-t border-border space-y-1 text-[10px] text-muted uppercase tracking-wider">
        <div>backend: {health?.status === "ok" ? "ok" : "?"}</div>
        <div>ollama: {health?.ollama_reachable ? "reachable" : "offline"}</div>
        <div>tier: {config?.security_tier || "?"}</div>
        <div>retries: {config?.max_retries ?? "?"}</div>
        <div>chroma: {config?.chroma_enabled ? "on" : "off"}</div>
      </div>

      <div className="px-3 py-2 border-t border-border">
        <button onClick={() => flush()} className="btn-ghost w-full" title="drop and recreate the chroma collection">
          flush memory
        </button>
      </div>
    </aside>
  );
}

function Row({ label, value, highlight = false }) {
  return (
    <div className="flex items-center justify-between">
      <span className="text-muted uppercase tracking-wider text-[10px]">{label}</span>
      <span className={`truncate ml-2 ${highlight ? "text-accent" : "text-fg"}`}>{value}</span>
    </div>
  );
}

function Bar({ label, pct, suffix, tone }) {
  const width = pct == null ? 0 : Math.max(0, Math.min(100, pct));
  const toneClass = {
    ok: "bg-ok",
    warn: "bg-warn",
    danger: "bg-danger",
    muted: "bg-muted",
  }[tone || "ok"];
  return (
    <div>
      <div className="flex items-center justify-between text-[10px] uppercase tracking-wider">
        <span className="text-muted">{label}</span>
        <span className="text-fg">{suffix}</span>
      </div>
      <div className="h-1.5 mt-1 bg-panel-2 rounded">
        <div className={`h-full rounded ${toneClass}`} style={{ width: `${width}%` }} />
      </div>
    </div>
  );
}

function pct(used, total) {
  if (used == null || total == null || !total) return null;
  return Math.round((used / total) * 100);
}

function tone(value, warn, danger) {
  if (value == null) return "muted";
  if (value >= danger) return "danger";
  if (value >= warn) return "warn";
  return "ok";
}
