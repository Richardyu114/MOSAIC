"""Offline local wheel source scanner with tag, metadata, SHA256, and Requires-Dist checks."""

from __future__ import annotations

import hashlib
import re
import zipfile
from pathlib import Path

from pydantic import BaseModel, Field


def normalize_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


class WheelArtifact(BaseModel):
    filename: str
    package: str
    version: str
    sha256: str
    tags: list[str] = Field(default_factory=list)
    requires_dist: list[str] = Field(default_factory=list)
    compatible: bool = True
    incompatibility_reason: str | None = None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _tag_is_compatible(tag: str, *, python_version: str | None, os_name: str | None) -> tuple[bool, str | None]:
    parts = tag.split("-")
    if len(parts) != 3:
        return True, None
    py_tag, _, plat_tag = parts

    if os_name and "linux" in os_name.lower():
        if "win" in plat_tag or "macosx" in plat_tag:
            return False, f"Wheel platform tag '{plat_tag}' is incompatible with OS '{os_name}'."

    if python_version and python_version != "unknown" and py_tag.startswith("cp"):
        ver_parts = python_version.split(".")
        if len(ver_parts) >= 2:
            expected_cp = f"cp{ver_parts[0]}{ver_parts[1]}"
            if py_tag != expected_cp and not py_tag.startswith("cp3"):
                return False, f"Wheel Python tag '{py_tag}' is incompatible with Python '{python_version}'."
            if py_tag.startswith("cp3") and py_tag != expected_cp and "abi3" not in tag:
                return False, f"Wheel CPython tag '{py_tag}' is incompatible with Python '{python_version}'."
    return True, None


def _parse_wheel_metadata(
    path: Path,
    *,
    python_version: str | None = None,
    os_name: str | None = None,
) -> WheelArtifact | None:
    parts = path.name[:-4].split("-") if path.name.endswith(".whl") else []
    if len(parts) < 5:
        return None
    pkg_guess = normalize_pkg_name(parts[0])
    ver_guess = parts[1]
    digest = _sha256_file(path)

    tags: list[str] = []
    requires: list[str] = []
    pkg_name = pkg_guess
    pkg_ver = ver_guess

    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            wheel_file = next((n for n in names if n.endswith(".dist-info/WHEEL")), None)
            meta_file = next((n for n in names if n.endswith(".dist-info/METADATA")), None)
            if wheel_file:
                for line in zf.read(wheel_file).decode("utf-8", errors="replace").splitlines():
                    if line.startswith("Tag:"):
                        tags.append(line.split(":", 1)[1].strip())
            if meta_file:
                for line in zf.read(meta_file).decode("utf-8", errors="replace").splitlines():
                    if line.startswith("Name:"):
                        pkg_name = normalize_pkg_name(line.split(":", 1)[1].strip())
                    elif line.startswith("Version:"):
                        pkg_ver = line.split(":", 1)[1].strip()
                    elif line.startswith("Requires-Dist:"):
                        req = line.split(":", 1)[1].strip()
                        if req:
                            requires.append(req)
    except (OSError, zipfile.BadZipFile) as exc:
        return WheelArtifact(
            filename=path.name,
            package=pkg_name,
            version=pkg_ver,
            sha256=digest,
            compatible=False,
            incompatibility_reason=f"Unreadable wheel archive: {exc}",
        )

    if not tags:
        tags = [f"{parts[2]}-{parts[3]}-{parts[4]}"]

    compat = False
    reason: str | None = None
    for tag in tags:
        ok, r = _tag_is_compatible(tag, python_version=python_version, os_name=os_name)
        if ok:
            compat = True
            break
        reason = r

    return WheelArtifact(
        filename=path.name,
        package=pkg_name,
        version=pkg_ver,
        sha256=digest,
        tags=tags,
        requires_dist=requires,
        compatible=compat,
        incompatibility_reason=None if compat else reason,
    )


def scan_local_wheels(wheel_dir: Path | None) -> dict[str, list[str]]:
    """Scan a local directory for `.whl` files and return `{normalized_pkg: [filenames]}`."""
    detailed = scan_local_wheels_detailed(wheel_dir)
    return {k: [a.filename for a in v] for k, v in detailed.items()}


def scan_local_wheels_detailed(
    wheel_dir: Path | None,
    *,
    python_version: str | None = None,
    os_name: str | None = None,
) -> dict[str, list[WheelArtifact]]:
    """Scan a local directory for `.whl` files with SHA256, tags, and Requires-Dist metadata."""
    if wheel_dir is None:
        return {}
    target = Path(wheel_dir)
    if not target.is_dir():
        return {}

    found: dict[str, list[WheelArtifact]] = {}
    for whl in sorted(target.glob("*.whl")):
        art = _parse_wheel_metadata(whl, python_version=python_version, os_name=os_name)
        if art is not None:
            found.setdefault(art.package, []).append(art)
    return {
        k: sorted(v, key=lambda a: (a.compatible, a.version, a.filename), reverse=True)
        for k, v in sorted(found.items())
    }


_PIN_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*==\s*([^;\s,]+)")


def check_pinned_requires(
    selected: dict[str, WheelArtifact],
    installed: dict[str, str],
) -> list[str]:
    """Validate pinned `pkg==version` Requires-Dist constraints among selected/installed builds."""
    errors: list[str] = []
    available_versions: dict[str, str] = {normalize_pkg_name(k): v for k, v in installed.items()}
    for pkg, art in selected.items():
        available_versions[pkg] = art.version

    for pkg, art in sorted(selected.items()):
        for req in art.requires_dist:
            if ";" in req:
                # Skip environment-marker conditional requirements in lightweight check.
                continue
            m = _PIN_RE.match(req.strip())
            if not m:
                continue
            dep_name = normalize_pkg_name(m.group(1))
            dep_ver = m.group(2)
            actual = available_versions.get(dep_name)
            if actual is not None and actual != dep_ver:
                errors.append(
                    f"Dependency conflict: '{pkg}=={art.version}' requires "
                    f"'{dep_name}=={dep_ver}', but '{actual}' is selected/installed."
                )
    return errors
