import { useMemo, useState } from "react";
import { useAppStore } from "../store/useAppStore.js";

// Renders the serialisable tree dict that WorkspaceManager publishes via the
// workspace_tree event. Folders collapse/expand on click; files are
// non-interactive in this phase (Phase 4 spec).

export default function WorkspaceTree() {
  const tree = useAppStore((s) => s.workspaceTree);

  const totals = useMemo(() => countNodes(tree), [tree]);

  return (
    <section className="panel">
      <header className="panel-header">
        <span className="panel-title">Workspace</span>
        <span className="pill bg-panel-2 text-muted">
          {totals.files} file{totals.files === 1 ? "" : "s"}
        </span>
      </header>
      <div className="flex-1 overflow-auto px-3 py-2 text-xs">
        {!tree ? (
          <div className="text-muted py-6 text-center">no writes yet</div>
        ) : (
          <>
            <div className="text-muted mb-1">root: {tree.root}</div>
            <Node node={tree} depth={0} />
          </>
        )}
      </div>
    </section>
  );
}

function Node({ node, depth }) {
  const [open, setOpen] = useState(depth < 1);
  const pad = { paddingLeft: `${depth * 12}px` };

  if (node.type === "file") {
    return (
      <div style={pad} className="flex items-center justify-between py-0.5">
        <span className="text-fg truncate">📄 {node.name}</span>
        <span className="text-muted ml-2">{formatSize(node.size)}</span>
      </div>
    );
  }
  const children = node.children || [];
  return (
    <div>
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        style={pad}
        className="w-full text-left py-0.5 text-fg hover:text-accent"
      >
        {open ? "▾" : "▸"} 📁 {node.name || "/"}
        <span className="text-muted ml-2">({children.length})</span>
      </button>
      {open && children.map((child, i) => <Node key={i} node={child} depth={depth + 1} />)}
    </div>
  );
}

function formatSize(bytes) {
  if (typeof bytes !== "number") return "";
  if (bytes < 1024) return `${bytes}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)}K`;
  return `${(bytes / (1024 * 1024)).toFixed(1)}M`;
}

function countNodes(node) {
  if (!node) return { files: 0, dirs: 0 };
  if (node.type === "file") return { files: 1, dirs: 0 };
  let files = 0;
  let dirs = 1;
  for (const child of node.children || []) {
    const sub = countNodes(child);
    files += sub.files;
    dirs += sub.dirs;
  }
  return { files, dirs };
}
