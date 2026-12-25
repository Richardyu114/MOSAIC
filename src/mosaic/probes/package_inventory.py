"""Probe inspecting installed Python package metadata inside the workload interpreter."""

from __future__ import annotations

from mosaic.probes import ProbeResult, ProbeRunner, execute_python_probe

PROBE_ID = "package_inventory"
DEFAULT_PACKAGES = ("torch", "triton", "sglang", "vllm", "aiter", "rocm")


def build_package_inventory_script(packages: tuple[str, ...] | None = None) -> str:
    pkg_repr = repr(packages) if packages is not None else "None"
    return f"""
import importlib.metadata, json
target = {pkg_repr}
found = {{}}
if target is None:
    for dist in importlib.metadata.distributions():
        name = dist.metadata.get("Name") or ""
        if name:
            found[name.lower().replace("_", "-")] = dist.version
else:
    for pkg in target:
        try:
            found[pkg] = importlib.metadata.version(pkg)
        except importlib.metadata.PackageNotFoundError:
            pass
payload = {{
    "schema_version": 1,
    "probe_id": "package_inventory",
    "probe_version": "1",
    "status": "ok",
    "observed": {{"packages": dict(sorted(found.items()))}},
    "warnings": [],
    "error": None,
}}
print(json.dumps(payload))
"""


def run_package_inventory_probe(
    workload_python: str,
    *,
    packages: tuple[str, ...] | None = DEFAULT_PACKAGES,
    runner: ProbeRunner | None = None,
) -> ProbeResult:
    return execute_python_probe(
        workload_python,
        PROBE_ID,
        build_package_inventory_script(packages),
        runner=runner,
    )
