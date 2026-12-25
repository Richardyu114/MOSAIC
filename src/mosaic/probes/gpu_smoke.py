"""Opt-in GPU compute smoke probe executed inside the workload interpreter (--verify-gpu)."""

from __future__ import annotations

from mosaic.probes import ProbeResult, ProbeRunner, execute_python_probe

PROBE_ID = "gpu_smoke"
PROBE_SCRIPT = """
import json
try:
    import torch
except ImportError:
    print(json.dumps({
        "schema_version": 1,
        "probe_id": "gpu_smoke",
        "probe_version": "1",
        "status": "unavailable",
        "observed": {"verified_count": None, "results": []},
        "warnings": ["PyTorch not installed; GPU smoke test unavailable."],
        "error": None,
    }))
    raise SystemExit(0)

if not torch.cuda.is_available():
    print(json.dumps({
        "schema_version": 1,
        "probe_id": "gpu_smoke",
        "probe_version": "1",
        "status": "failed",
        "observed": {"verified_count": 0, "results": []},
        "warnings": [],
        "error": "No GPU device available in workload interpreter.",
    }))
    raise SystemExit(0)

count = int(torch.cuda.device_count())
results = []
verified = 0
for idx in range(count):
    try:
        device = torch.device(f"cuda:{idx}")
        x = torch.ones((16, 16), device=device, dtype=torch.float32)
        y = (x @ x).sum().item()
        ok = abs(float(y) - 4096.0) < 1e-2
        if ok:
            verified += 1
        results.append({"index": idx, "status": "passed" if ok else "failed", "checksum": float(y)})
    except Exception as exc:
        results.append({"index": idx, "status": "failed", "error": str(exc)})

overall = "ok" if verified == count and count > 0 else "failed"
print(json.dumps({
    "schema_version": 1,
    "probe_id": "gpu_smoke",
    "probe_version": "1",
    "status": overall,
    "observed": {"verified_count": verified, "results": results},
    "warnings": [],
    "error": None if overall == "ok" else f"Verified {verified}/{count} visible devices.",
}))
"""


def run_gpu_smoke_probe(
    workload_python: str,
    *,
    runner: ProbeRunner | None = None,
) -> ProbeResult:
    return execute_python_probe(workload_python, PROBE_ID, PROBE_SCRIPT, runner=runner)
