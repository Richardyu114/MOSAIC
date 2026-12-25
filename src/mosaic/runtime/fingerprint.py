"""Deterministic SHA256 fingerprinting for runtime snapshots."""

from __future__ import annotations

import hashlib
import json

from mosaic.runtime.capabilities import RuntimeSnapshot


def compute_env_fingerprint(snapshot: RuntimeSnapshot) -> str:
    """Compute a stable short SHA256 digest of the runtime environment."""
    payload = {
        "runtime": snapshot.runtime,
        "os": snapshot.base.os,
        "workload_python_version": snapshot.base.workload_python_version,
        "workload_python_executable": snapshot.base.workload_python_executable,
        "rocm_version": snapshot.base.rocm_version,
        "image_digest": snapshot.base.image_digest,
        "frameworks": sorted(snapshot.base.frameworks.items()),
        "device_arch": sorted(snapshot.devices.arch),
        "device_inventory_count": snapshot.devices.inventory_count,
        "device_visibility_hints": {
            k: snapshot.devices.visibility_hints[k]
            for k in sorted(snapshot.devices.visibility_hints)
        },
        "device_visible": snapshot.devices.visible,
        "device_visibility_verified": snapshot.devices.visibility_verified,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]
