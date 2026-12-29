"""Offline local wheel source scanner with metadata, ABI, machine, Requires-Python, markers, and transitive solver."""

from __future__ import annotations

import hashlib
import platform
import re
import zipfile
from pathlib import Path

from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import Version
from pydantic import BaseModel, Field


def normalize_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


class WheelArtifact(BaseModel):
    filename: str
    package: str
    version: str
    sha256: str
    tags: list[str] = Field(default_factory=list)
    requires_python: str | None = None
    requires_dist: list[str] = Field(default_factory=list)
    compatible: bool = True
    incompatibility_reason: str | None = None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _spec_satisfied(version: str, spec_clause: str) -> bool:
    return SpecifierSet(spec_clause).contains(version, prereleases=True)


def _marker_active(
    marker: str, *, python_version: str | None, os_name: str | None = None
) -> bool:
    if not marker:
        return True
    env = {"extra": ""}
    if python_version and python_version != "unknown":
        env["python_version"] = ".".join(python_version.split(".")[:2])
        env["python_full_version"] = python_version
    if os_name:
        for system in ("linux", "darwin", "win32"):
            if system in os_name.lower():
                env["sys_platform"] = system
                break
    return Marker(marker).evaluate(env)


def _parse_requirement(req: str) -> tuple[str, str, str]:
    parsed = Requirement(req)
    if parsed.url or parsed.extras:
        raise ValueError(f"Direct references and requested extras need explicit resolution: {parsed.name}")
    return normalize_pkg_name(parsed.name), str(parsed.specifier), str(parsed.marker or "")


def _tag_is_compatible(
    tag: str,
    *,
    python_version: str | None,
    os_name: str | None,
    machine: str | None = None,
) -> tuple[bool, str | None]:
    parts = tag.split("-")
    if len(parts) != 3:
        return False, f"Malformed wheel tag '{tag}'."
    py_tag, abi_tag, plat_tag = parts

    if os_name and "linux" in os_name.lower():
        if "win" in plat_tag or "macosx" in plat_tag:
            return False, f"Wheel platform tag '{plat_tag}' is incompatible with OS '{os_name}'."

    if plat_tag != "any":
        cur_machine = (machine or platform.machine()).lower()
        if cur_machine in {"x86_64", "amd64"} and "aarch64" in plat_tag and "x86_64" not in plat_tag:
            return False, f"Wheel platform '{plat_tag}' is incompatible with machine '{cur_machine}'."
        if cur_machine in {"aarch64", "arm64"} and "x86_64" in plat_tag and "aarch64" not in plat_tag:
            return False, f"Wheel platform '{plat_tag}' is incompatible with machine '{cur_machine}'."

    if python_version and python_version != "unknown" and py_tag.startswith("cp"):
        ver_parts = python_version.split(".")
        if len(ver_parts) >= 2:
            expected_cp = f"cp{ver_parts[0]}{ver_parts[1]}"
            if py_tag != expected_cp and abi_tag != "abi3":
                return False, f"Wheel Python tag '{py_tag}' is incompatible with Python '{python_version}'."
            if abi_tag.startswith("cp") and abi_tag not in {expected_cp, f"{expected_cp}t"}:
                return False, f"Wheel ABI tag '{abi_tag}' is incompatible with Python '{py_tag}'/'{python_version}'."
    elif py_tag.startswith("cp") and abi_tag.startswith("cp") and py_tag != abi_tag.rstrip("t"):
        return False, f"Wheel Python/ABI tag mismatch: '{py_tag}-{abi_tag}'."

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
    requires_python: str | None = None
    pkg_name = pkg_guess
    pkg_ver = ver_guess
    has_wheel = False
    has_metadata = False

    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            wheel_file = next((n for n in names if n.endswith(".dist-info/WHEEL")), None)
            meta_file = next((n for n in names if n.endswith(".dist-info/METADATA")), None)
            if wheel_file:
                has_wheel = True
                for line in zf.read(wheel_file).decode("utf-8", errors="replace").splitlines():
                    if line.startswith("Tag:"):
                        tags.append(line.split(":", 1)[1].strip())
            if meta_file:
                has_metadata = True
                for line in zf.read(meta_file).decode("utf-8", errors="replace").splitlines():
                    if line.startswith("Name:"):
                        pkg_name = normalize_pkg_name(line.split(":", 1)[1].strip())
                    elif line.startswith("Version:"):
                        pkg_ver = line.split(":", 1)[1].strip()
                    elif line.startswith("Requires-Python:"):
                        requires_python = line.split(":", 1)[1].strip() or None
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

    if not has_wheel or not has_metadata:
        return WheelArtifact(
            filename=path.name,
            package=pkg_name,
            version=pkg_ver,
            sha256=digest,
            compatible=False,
            incompatibility_reason="Wheel archive is missing .dist-info/WHEEL or .dist-info/METADATA.",
        )

    if requires_python and python_version and python_version != "unknown":
        if not _spec_satisfied(python_version, requires_python):
            return WheelArtifact(
                filename=path.name,
                package=pkg_name,
                version=pkg_ver,
                sha256=digest,
                tags=tags,
                requires_python=requires_python,
                requires_dist=requires,
                compatible=False,
                incompatibility_reason=(
                    f"Requires-Python '{requires_python}' is incompatible with '{python_version}'."
                ),
            )

    if pkg_name == "torch":
        low = pkg_ver.lower()
        if "+cu" in low:
            return WheelArtifact(
                filename=path.name,
                package=pkg_name,
                version=pkg_ver,
                sha256=digest,
                tags=tags,
                requires_python=requires_python,
                requires_dist=requires,
                compatible=False,
                incompatibility_reason=f"CUDA torch wheel '{pkg_ver}' is incompatible with AMD ROCm.",
            )
        if "+cpu" in low:
            return WheelArtifact(
                filename=path.name,
                package=pkg_name,
                version=pkg_ver,
                sha256=digest,
                tags=tags,
                requires_python=requires_python,
                requires_dist=requires,
                compatible=False,
                incompatibility_reason=f"CPU-only torch wheel '{pkg_ver}' is incompatible with AMD ROCm.",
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
        requires_python=requires_python,
        requires_dist=requires,
        compatible=compat,
        incompatibility_reason=None if compat else reason,
    )


def scan_local_wheels(wheel_dir: Path | None) -> dict[str, list[str]]:
    detailed = scan_local_wheels_detailed(wheel_dir)
    return {k: [a.filename for a in v] for k, v in detailed.items()}


def scan_local_wheels_detailed(
    wheel_dir: Path | None,
    *,
    python_version: str | None = None,
    os_name: str | None = None,
) -> dict[str, list[WheelArtifact]]:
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
        k: sorted(
            v,
            key=lambda a: (a.compatible, Version(a.version), a.filename),
            reverse=True,
        )
        for k, v in sorted(found.items())
    }


def _check_selection_requirements(
    selected: dict[str, WheelArtifact],
    installed: dict[str, str],
    *,
    python_version: str | None,
    os_name: str | None = None,
) -> list[str]:
    errors: list[str] = []
    available: dict[str, str] = {normalize_pkg_name(k): v for k, v in installed.items()}
    for pkg, art in selected.items():
        available[pkg] = art.version

    for pkg, art in sorted(selected.items()):
        for raw_req in art.requires_dist:
            parsed = _parse_requirement(raw_req)
            if parsed is None:
                continue
            dep_name, spec, marker = parsed
            if not _marker_active(marker, python_version=python_version, os_name=os_name):
                continue
            actual = available.get(dep_name)
            if actual is None:
                errors.append(
                    f"Missing required dependency: '{pkg}=={art.version}' requires '{raw_req.strip()}'."
                )
            elif spec and not _spec_satisfied(actual, spec):
                errors.append(
                    f"Dependency conflict: '{pkg}=={art.version}' requires "
                    f"'{dep_name}{spec}', but '{actual}' is selected/installed."
                )
    return errors


def check_pinned_requires(
    selected: dict[str, WheelArtifact],
    installed: dict[str, str],
    *,
    python_version: str | None = None,
    os_name: str | None = None,
) -> list[str]:
    return _check_selection_requirements(
        selected, installed, python_version=python_version, os_name=os_name
    )


def solve_compatible_wheels(
    packages_to_install: list[str],
    available: dict[str, list[WheelArtifact]],
    installed: dict[str, str],
    *,
    python_version: str | None,
    os_name: str | None = None,
) -> tuple[dict[str, WheelArtifact] | None, list[str]]:
    """Backtracking solver expanding transitive dependencies across compatible local wheels."""
    if not packages_to_install:
        return {}, []

    installed_norm = {normalize_pkg_name(k): v for k, v in installed.items()}
    roots = tuple(dict.fromkeys(normalize_pkg_name(p) for p in packages_to_install))
    last_errors: list[str] = []

    def search(
        pending: tuple[str, ...], chosen: dict[str, WheelArtifact]
    ) -> dict[str, WheelArtifact] | None:
        nonlocal last_errors
        if not pending:
            return chosen
        pkg, rest = pending[0], pending[1:]
        choices = [a for a in available.get(pkg, []) if a.compatible]
        if not choices:
            reasons = sorted({a.incompatibility_reason or "incompatible" for a in available.get(pkg, [])})
            last_errors = [f"No compatible wheel for {pkg}: {', '.join(reasons) or 'missing'}."]
            return None

        # Grow only this branch. A discarded version must not contribute packages.
        for candidate in choices:
            branch = {**chosen, pkg: candidate}
            needed = dict.fromkeys(rest)
            errors = []
            for art in branch.values():
                for raw in art.requires_dist:
                    try:
                        req = Requirement(raw)
                        if req.marker and not _marker_active(
                            str(req.marker), python_version=python_version, os_name=os_name
                        ):
                            continue
                        dep, spec, _ = _parse_requirement(raw)
                        actual = branch[dep].version if dep in branch else installed_norm.get(dep)
                        if actual is None:
                            needed[dep] = None
                        elif spec and not _spec_satisfied(actual, spec):
                            errors.append(f"{art.package} requires {dep}{spec}, found {actual}.")
                    except ValueError:
                        errors.append(f"Unresolved requirement in {art.filename}.")
            if errors:
                last_errors = errors
                continue
            solved = search(tuple(needed), branch)
            if solved is not None:
                return solved
        return None

    result = search(roots, {})
    return result, last_errors if result is None else []
