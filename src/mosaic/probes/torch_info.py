"""Probe inspecting PyTorch/ROCm availability inside the workload interpreter."""

from __future__ import annotations

from mosaic.probes import ProbeResult, ProbeRunner, execute_python_probe

PROBE_ID = "torch_info"
PROBE_SCRIPT = """
import json
try:
    import torch
except ImportError as exc:
    print(json.dumps({
        "schema_version": 1,
        "probe_id": "torch_info",
        "probe_version": "1",
        "status": "missing",
        "observed": {"installed": False},
        "warnings": ["PyTorch is not installed in the workload interpreter."],
        "error": str(exc),
    }))
    raise SystemExit(0)

hip_ver = getattr(getattr(torch, "version", None), "hip", None)
backend = "HIP" if hip_ver else ("CUDA" if getattr(getattr(torch, "version", None), "cuda", None) else "CPU")
print(json.dumps({
    "schema_version": 1,
    "probe_id": "torch_info",
    "probe_version": "1",
    "status": "ok",
    "observed": {
        "installed": True,
        "torch_version": getattr(torch, "__version__", "unknown"),
        "hip_version": hip_ver,
        "backend": backend,
        "gpu_available": bool(torch.cuda.is_available()),
        "device_count": int(torch.cuda.device_count()),
    },
    "warnings": [],
    "error": None,
}))
"""


def run_torch_info_probe(
    workload_python: str,
    *,
    runner: ProbeRunner | None = None,
) -> ProbeResult:
    return execute_python_probe(workload_python, PROBE_ID, PROBE_SCRIPT, runner=runner)
