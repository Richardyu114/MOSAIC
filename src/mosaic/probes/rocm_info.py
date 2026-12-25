"""Probe reporting ROCm userspace version and toolkit availability."""

from __future__ import annotations

import shutil
from pathlib import Path

from mosaic.probes import ProbeResult

PROBE_ID = "rocm_info"


def run_rocm_info_probe(
    *,
    rocm_root: Path = Path("/opt/rocm"),
    which=shutil.which,
) -> ProbeResult:
    version: str | None = None
    for candidate in (rocm_root / ".info" / "version", rocm_root / ".info" / "version-dev"):
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                version = text.splitlines()[0]
                break

    tools = {
        "hipcc": bool(which("hipcc")),
        "rocminfo": bool(which("rocminfo")),
        "amd-smi": bool(which("amd-smi")),
        "rocprofv3": bool(which("rocprofv3")),
        "rocprof-compute": bool(which("rocprof-compute")),
    }
    present = version is not None or rocm_root.exists()
    return ProbeResult(
        probe_id=PROBE_ID,
        status="ok" if present else "missing",
        observed={
            "rocm_root": str(rocm_root),
            "rocm_version": version,
            "tools": tools,
        },
        warnings=[] if present else [f"ROCm userspace not detected under {rocm_root}"],
    )
