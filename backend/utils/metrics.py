"""System metrics collection.

Backs GET /api/metrics. CPU + RAM via psutil; GPU VRAM via pynvml. Per
CLAUDE.md, pynvml must degrade gracefully to null on systems without
NVIDIA drivers (CI, docker without --gpus, AMD/Apple hardware). This
module never crashes the endpoint -- it returns Nones and logs once.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

import psutil

from backend.utils.logging_config import get_logger

log = get_logger(__name__)

_TOTAL_RAM_GB = 16.0  # per CLAUDE.md hardware spec
_RTX_2050_VRAM_MB = 4096  # per CLAUDE.md hardware spec

_nvml_lock = threading.Lock()
_nvml_state: dict[str, object] = {"initialised": False, "handle": None, "available": False}


@dataclass(slots=True)
class SystemMetrics:
    """Snapshot returned by GET /api/metrics."""

    cpu_percent: float
    ram_used_gb: float
    ram_total_gb: float
    gpu_vram_used_mb: int | None
    gpu_vram_total_mb: int | None
    active_agent: str | None
    queue_depth: int
    dry_run: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "cpu_percent": self.cpu_percent,
            "ram_used_gb": self.ram_used_gb,
            "ram_total_gb": self.ram_total_gb,
            "gpu_vram_used_mb": self.gpu_vram_used_mb,
            "gpu_vram_total_mb": self.gpu_vram_total_mb,
            "active_agent": self.active_agent,
            "queue_depth": self.queue_depth,
            "dry_run": self.dry_run,
        }


def _try_init_nvml() -> None:
    """One-shot pynvml init. Idempotent across calls and threads."""

    with _nvml_lock:
        if _nvml_state["initialised"]:
            return
        _nvml_state["initialised"] = True
        try:
            import pynvml  # type: ignore[import-not-found]

            pynvml.nvmlInit()
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            _nvml_state["handle"] = handle
            _nvml_state["available"] = True
            log.info("nvml_initialised")
        except (ImportError, Exception) as exc:  # noqa: BLE001 - pynvml raises ad-hoc
            _nvml_state["available"] = False
            log.info("nvml_unavailable", error=str(exc))


def _read_gpu_vram() -> tuple[int | None, int | None]:
    """Return (used_mb, total_mb) or (None, None) when NVML is unavailable."""

    _try_init_nvml()
    if not _nvml_state["available"]:
        return None, None
    try:
        import pynvml  # type: ignore[import-not-found]

        info = pynvml.nvmlDeviceGetMemoryInfo(_nvml_state["handle"])
        used_mb = int(info.used // (1024 * 1024))
        total_mb = int(info.total // (1024 * 1024))
        return used_mb, total_mb
    except Exception as exc:  # noqa: BLE001 - pynvml raises ad-hoc
        log.warning("nvml_read_failed", error=str(exc))
        return None, _RTX_2050_VRAM_MB


def collect(*, active_agent: str | None, queue_depth: int, dry_run: bool) -> SystemMetrics:
    """Build a SystemMetrics snapshot. Safe to call from any thread."""

    cpu = psutil.cpu_percent(interval=None)
    vm = psutil.virtual_memory()
    ram_used_gb = round((vm.total - vm.available) / (1024**3), 2)
    ram_total_gb = round(vm.total / (1024**3), 2) or _TOTAL_RAM_GB

    gpu_used, gpu_total = _read_gpu_vram()

    return SystemMetrics(
        cpu_percent=round(cpu, 1),
        ram_used_gb=ram_used_gb,
        ram_total_gb=ram_total_gb,
        gpu_vram_used_mb=gpu_used,
        gpu_vram_total_mb=gpu_total,
        active_agent=active_agent,
        queue_depth=queue_depth,
        dry_run=dry_run,
    )


def shutdown_nvml() -> None:
    """Release NVML on backend shutdown."""

    with _nvml_lock:
        if not _nvml_state.get("available"):
            return
        try:
            import pynvml  # type: ignore[import-not-found]

            pynvml.nvmlShutdown()
        except Exception as exc:  # noqa: BLE001
            log.warning("nvml_shutdown_failed", error=str(exc))
        finally:
            _nvml_state["available"] = False
            _nvml_state["handle"] = None
            _nvml_state["initialised"] = False
