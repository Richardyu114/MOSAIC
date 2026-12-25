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
        "python_version": snapshot.base.python_version,
        "rocm_version": snapshot.base.rocm_version,
        "image_digest": snapshot.base.image_digest,
        "frameworks": sorted(snapshot.base.frameworks.items()),
        "device_arch": sorted(snapshot.devices.arch),
        "device_visible": snapshot.devices.visible,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:16]
