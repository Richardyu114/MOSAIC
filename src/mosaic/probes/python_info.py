"""Probe reporting Python interpreter identity without resolving venv symlinks."""

from __future__ import annotations

from mosaic.probes import ProbeResult, ProbeRunner, execute_python_probe

PROBE_ID = "python_info"
PROBE_SCRIPT = """
import json, platform, sys
payload = {
    "schema_version": 1,
    "probe_id": "python_info",
    "probe_version": "1",
    "status": "ok",
    "observed": {
        "python_version": platform.python_version(),
        "python_executable": sys.executable,
        "prefix": sys.prefix,
        "base_prefix": sys.base_prefix,
        "is_venv": sys.prefix != sys.base_prefix,
    },
    "warnings": [],
    "error": None,
}
print(json.dumps(payload))
"""


def run_python_info_probe(
    workload_python: str,
    *,
    runner: ProbeRunner | None = None,
) -> ProbeResult:
    return execute_python_probe(workload_python, PROBE_ID, PROBE_SCRIPT, runner=runner)
