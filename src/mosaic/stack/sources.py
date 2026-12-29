"""Offline local wheel source scanner (no network access)."""

from __future__ import annotations

from pathlib import Path


def normalize_pkg_name(name: str) -> str:
    return name.strip().lower().replace("_", "-")


def scan_local_wheels(wheel_dir: Path | None) -> dict[str, list[str]]:
    """Scan a local directory for `.whl` files and return `{normalized_pkg: [filenames]}`."""
    if wheel_dir is None:
        return {}
    target = Path(wheel_dir)
    if not target.is_dir():
        return {}

    found: dict[str, list[str]] = {}
    for whl in sorted(target.glob("*.whl")):
        stem = whl.name
        parts = stem.split("-")
        if len(parts) < 2:
            continue
        pkg = normalize_pkg_name(parts[0])
        found.setdefault(pkg, []).append(whl.name)
    return {k: sorted(v) for k, v in sorted(found.items())}
