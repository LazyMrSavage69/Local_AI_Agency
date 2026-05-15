"""Security Auditor Agent.

Phase 2 role (PROMPT.md): consume the Backend Dev's generated Python files,
run bandit over them, and emit the findings as a structured JSON artifact.
Runs on qwen2.5-coder:7b; the LLM augments raw bandit output with prose
remediations and prioritisation. HIGH-severity findings escalate the task
to status=needs_approval automatically so the dashboard's Approval Panel
gates progression of the pipeline.

bandit is invoked via asyncio.create_subprocess_exec WITHOUT shell=True
(CLAUDE.md non-negotiable). All file writes happen inside a tempfile-managed
directory; nothing touches ./workspace.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any, ClassVar

from backend.agents.base_agent import AgentOutput, AgentParseError, AgentTask, BaseAgent
from backend.utils.logging_config import get_logger

log = get_logger(__name__)


class SecurityAuditorAgent(BaseAgent):
    """Run bandit over backend_dev's output and triage the findings via LLM."""

    agent_id: ClassVar[str] = "security_auditor"
    description: ClassVar[str] = "Static-analysis auditor: bandit + LLM-augmented remediations."
    temperature: ClassVar[float] = 0.1

    BANDIT_TIMEOUT_S: ClassVar[float] = 90.0

    def __init__(self, **kwargs: Any) -> None:
        from backend.config import get_settings

        kwargs.setdefault("model", get_settings().security_auditor_model)
        super().__init__(**kwargs)

    # ---- BaseAgent overrides --------------------------------------------

    async def execute(self, task: AgentTask) -> AgentOutput:
        """Pre-compute bandit findings, then run the standard LLM loop.

        Bandit runs deterministically once; only the LLM triage step is
        subject to the retry/pause policy. The merged artifact attaches
        both the raw findings and the LLM's prioritisation.
        """

        files = self._extract_files(task.previous_outputs)
        py_files = [f for f in files if f["path"].endswith(".py")]
        non_py_files = [f for f in files if not f["path"].endswith(".py")]
        bandit_report = await self._run_bandit(py_files)

        # Hand bandit results + the file list to the LLM via context so
        # build_user_message can render them without re-walking previous_outputs.
        augmented = task.model_copy(
            update={
                "context": {
                    **task.context,
                    "_bandit_report": bandit_report,
                    "_files_under_review": [f["path"] for f in files],
                    "_python_files": [f["path"] for f in py_files],
                    # Pass the non-Python file content so the LLM can do a
                    # best-effort manual review. Truncate aggressively -- the
                    # auditor only needs enough context to spot obvious
                    # patterns, not to re-derive the whole project.
                    "_non_python_excerpts": [
                        {"path": f["path"], "content": f["content"][:2000]}
                        for f in non_py_files[:20]
                    ],
                }
            }
        )

        output = await super().execute(augmented)
        if output.status != "success":
            # Already routed to needs_approval / failure by the base class.
            return output

        merged_artifacts = dict(output.artifacts)
        merged_artifacts["bandit"] = bandit_report
        merged_artifacts["files_under_review"] = [f["path"] for f in py_files]

        # Promote the output to needs_approval when bandit found anything HIGH.
        high_count = sum(
            1
            for r in bandit_report.get("results", [])
            if str(r.get("severity", "")).upper() == "HIGH"
        )
        if high_count > 0:
            return output.model_copy(
                update={
                    "status": "needs_approval",
                    "artifacts": merged_artifacts,
                    "reasoning": (
                        f"{output.reasoning}\n\n"
                        f"AUTO-ESCALATION: bandit reported {high_count} HIGH-severity finding(s); "
                        "human review required before continuing the pipeline."
                    ),
                }
            )
        return output.model_copy(update={"artifacts": merged_artifacts})

    def system_prompt(self) -> str:
        return (
            "You are the SECURITY AUDITOR agent inside AgentForge. You have been "
            "handed: (a) the list of files produced by the Code Developer agent, "
            "and (b) raw bandit static-analysis findings for any Python files in "
            "the set (bandit is skipped if there are no .py files).\n\n"
            "Your job is to: (1) summarise what was reviewed, (2) keep every "
            "bandit finding the tool reported, and (3) optionally add additional "
            "findings for non-Python files based on review of their content "
            "(e.g. dangerous patterns in JS/TS/Go/Rust). Be conservative -- only "
            "flag things you're sure about.\n\n"
            "Required output schema (top-level JSON object):\n"
            "  - summary (string, one paragraph)\n"
            "  - severity_counts (object: HIGH, MEDIUM, LOW -- integers)\n"
            "  - findings (array of objects: test_id, filename, line_number?, "
            "severity, confidence, issue, remediation, priority)\n"
            "      * For bandit-sourced findings, set test_id to the bandit test_id "
            "        (e.g. 'B101').\n"
            "      * For LLM-sourced findings, prefix with 'LLM-' (e.g. 'LLM-XSS-001').\n"
            "      * priority is one of 'critical', 'high', 'medium', 'low', 'info'.\n"
            "      * remediation is one or two concrete sentences; no boilerplate.\n"
            "  - recommendations (array of strings: cross-cutting hardening advice, "
            "may be empty)\n\n"
            "Constraints:\n"
            "  - Preserve every test_id and line_number from the bandit report.\n"
            "  - Do NOT invent severity numbers; map honestly.\n"
            "  - If no findings exist (bandit clean and no manual flags), return an "
            "empty findings array and still emit a summary + recommendations.\n"
        )

    def build_user_message(self, task: AgentTask) -> str:
        report = task.context.get("_bandit_report") if isinstance(task.context, dict) else None
        files = task.context.get("_files_under_review") if isinstance(task.context, dict) else []
        prior_error = task.context.get("_previous_error") if isinstance(task.context, dict) else None
        notes = f"\n\nPrior attempt failure context: {prior_error}\n" if prior_error else ""
        return (
            f"Files reviewed: {files}\n"
            f"Bandit report (raw):\n```json\n{json.dumps(report, indent=2)}\n```"
            + notes
            + "\n\nProduce the audit now. Reasoning section first (numbered steps), then "
            "a single fenced ```json``` block matching the schema."
        )

    def parse_response(self, content: str, task: AgentTask) -> AgentOutput:
        data = self.extract_json_block(content)
        self._validate_audit(data)
        reasoning = self._extract_reasoning(content) or "(no reasoning trace)"
        return AgentOutput(
            task_id=task.task_id,
            agent_id=self.agent_id,
            status="success",
            artifacts={"audit": data},
            reasoning=reasoning,
            next_suggested_agent=None,
        )

    # ---- Validation ------------------------------------------------------

    @classmethod
    def _validate_audit(cls, data: dict[str, Any]) -> None:
        for key in ("summary", "severity_counts", "findings", "recommendations"):
            if key not in data:
                raise AgentParseError(f"audit missing required key '{key}'")
        if not isinstance(data["findings"], list):
            raise AgentParseError("audit.findings must be an array")
        if not isinstance(data["recommendations"], list):
            raise AgentParseError("audit.recommendations must be an array")
        if not isinstance(data["severity_counts"], dict):
            raise AgentParseError("audit.severity_counts must be an object")
        for i, f in enumerate(data["findings"]):
            if not isinstance(f, dict):
                raise AgentParseError(f"audit.findings[{i}] is not an object")
            for required in ("test_id", "severity", "issue", "remediation", "priority"):
                if required not in f:
                    raise AgentParseError(f"audit.findings[{i}] missing '{required}'")
            if str(f.get("priority", "")).lower() not in {
                "critical",
                "high",
                "medium",
                "low",
                "info",
            }:
                raise AgentParseError(
                    f"audit.findings[{i}].priority must be one of critical/high/medium/low/info"
                )

    # ---- Bandit subprocess ----------------------------------------------

    async def _run_bandit(self, py_files: list[dict[str, Any]]) -> dict[str, Any]:
        """Materialise files into a temp dir, run bandit, return parsed findings."""

        if not py_files:
            return {
                "scan_method": "skipped_no_python_files",
                "results": [],
                "metrics": {},
                "errors": [],
            }

        tmpdir = tempfile.mkdtemp(prefix="agentforge-bandit-")
        try:
            tmp = Path(tmpdir)
            for f in py_files:
                # _validate_path already ran in backend_dev; defence-in-depth here.
                relative = f["path"].lstrip("/\\")
                if ".." in Path(relative).parts:
                    log.warning("bandit_skipping_traversal", path=f["path"])
                    continue
                target = tmp / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(f["content"], encoding="utf-8")

            return await self._invoke_bandit(tmp)
        finally:
            self._cleanup_tmp(tmpdir)

    async def _invoke_bandit(self, target_dir: Path) -> dict[str, Any]:
        """Call bandit with --format json. Returns a normalised report."""

        try:
            proc = await asyncio.create_subprocess_exec(
                "bandit",
                "-r",
                str(target_dir),
                "-f",
                "json",
                "--quiet",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            log.warning("bandit_not_installed")
            return {
                "scan_method": "bandit_not_installed",
                "results": [],
                "metrics": {},
                "errors": [{"reason": "bandit binary not on PATH"}],
            }

        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=self.BANDIT_TIMEOUT_S)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            log.warning("bandit_timeout", timeout_s=self.BANDIT_TIMEOUT_S)
            return {
                "scan_method": "bandit_timeout",
                "results": [],
                "metrics": {},
                "errors": [{"reason": f"bandit exceeded {self.BANDIT_TIMEOUT_S}s"}],
            }

        # Bandit returns non-zero when issues are found; that's not an error for us.
        raw = stdout.decode(errors="replace").strip()
        if not raw:
            log.warning("bandit_empty_output", stderr=stderr.decode(errors="replace")[:500])
            return {
                "scan_method": "bandit_empty_output",
                "results": [],
                "metrics": {},
                "errors": [{"reason": "bandit produced no JSON on stdout"}],
            }

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            log.warning("bandit_unparseable_output", error=str(exc), head=raw[:200])
            return {
                "scan_method": "bandit_unparseable",
                "results": [],
                "metrics": {},
                "errors": [{"reason": f"json decode failed: {exc}"}],
            }

        prefix = str(target_dir)
        results = []
        for r in parsed.get("results", []):
            fname = str(r.get("filename", ""))
            # Strip the tempdir prefix so paths look relative again.
            if fname.startswith(prefix):
                fname = fname[len(prefix) :].lstrip("/\\")
            results.append(
                {
                    "filename": fname,
                    "line_number": r.get("line_number"),
                    "severity": r.get("issue_severity"),
                    "confidence": r.get("issue_confidence"),
                    "test_id": r.get("test_id"),
                    "test_name": r.get("test_name"),
                    "issue": r.get("issue_text"),
                    "code": r.get("code", "")[:500],
                }
            )
        return {
            "scan_method": "bandit",
            "results": results,
            "metrics": parsed.get("metrics", {}),
            "errors": parsed.get("errors", []),
        }

    @staticmethod
    def _cleanup_tmp(tmpdir: str) -> None:
        """Best-effort delete of the bandit work directory."""

        for root, dirs, files in os.walk(tmpdir, topdown=False):
            for name in files:
                try:
                    os.unlink(os.path.join(root, name))
                except OSError:
                    pass
            for name in dirs:
                try:
                    os.rmdir(os.path.join(root, name))
                except OSError:
                    pass
        try:
            os.rmdir(tmpdir)
        except OSError:
            pass

    # ---- Helpers ---------------------------------------------------------

    # Agents whose ``artifacts.files`` we treat as code under review. The
    # auditor pulls from the most recent successful one in the pipeline.
    DEV_AGENT_IDS: ClassVar[frozenset[str]] = frozenset(
        {"code_dev", "backend_dev", "frontend_dev"}
    )

    @classmethod
    def _extract_files(cls, previous_outputs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Pull the most recent dev-agent file list from prior outputs.

        Searches newest-first across any of the recognised dev agents, so
        the auditor works whether the pipeline used the generic
        ``code_dev`` agent or one of the legacy specialists.
        """

        accumulated: list[dict[str, Any]] = []
        for output in reversed(previous_outputs):
            if output.get("agent_id") not in cls.DEV_AGENT_IDS:
                continue
            if output.get("status") != "success":
                continue
            files = (output.get("artifacts") or {}).get("files")
            if not isinstance(files, list):
                continue
            for f in files:
                if isinstance(f, dict) and "path" in f and "content" in f:
                    accumulated.append(f)
            # Take the first dev agent we find (most recent). Multiple dev
            # steps in a single pipeline are unusual; if it happens, the
            # later one supersedes earlier ones.
            if accumulated:
                return accumulated
        return accumulated
