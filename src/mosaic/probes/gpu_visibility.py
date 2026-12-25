"""Probe measuring actual runtime GPU visibility inside the workload interpreter."""

from __future__ import annotations

from mosaic.probes import ProbeResult, ProbeRunner, execute_python_probe

PROBE_ID = "gpu_visibility"
PROBE_SCRIPT = """
import json
try:
    import torch
except ImportError:
    print(json.dumps({
        "schema_version": 1,
        "probe_id": "gpu_visibility",
        "probe_version": "1",
        "status": "unavailable",
        "observed": {"visible_count": None, "devices": [], "backend": "unknown"},
        "warnings": ["PyTorch not installed; runtime GPU visibility is unknown."],
        "error": None,
    }))
    raise SystemExit(0)

try:
    available = bool(torch.cuda.is_available())
    count = int(torch.cuda.device_count()) if available else 0
    devices = []
    for idx in range(count):
        name = torch.cuda.get_device_name(idx)
        props = torch.cuda.get_device_properties(idx)
        devices.append({
            "index": idx,
            "name": str(name),
            "arch": getattr(props, "gcnArchName", None),
        })
    hip_ver = getattr(getattr(torch, "version", None), "hip", None)
    backend = "HIP" if hip_ver else ("CUDA" if getattr(getattr(torch, "version", None), "cuda", None) else "CPU")
    print(json.dumps({
        "schema_version": 1,
        "probe_id": "gpu_visibility",
        "probe_version": "1",
        "status": "ok",
        "observed": {
            "visible_count": count,
            "devices": devices,
            "backend": backend,
        },
        "warnings": [],
        "error": None,
    }))
except Exception as exc:
    print(json.dumps({
        "schema_version": 1,
        "probe_id": "gpu_visibility",
        "probe_version": "1",
        "status": "failed",
        "observed": {"visible_count": None, "devices": [], "backend": "unknown"},
        "warnings": [],
        "error": str(exc),
    }))
"""


def run_gpu_visibility_probe(
    workload_python: str,
    *,
    runner: ProbeRunner | None = None,
) -> ProbeResult:
    return execute_python_probe(workload_python, PROBE_ID, PROBE_SCRIPT, runner=runner)
