"""Offline local wheel source scanner with metadata, ABI, machine, Requires-Python, markers, and transitive solver."""

from __future__ import annotations

import hashlib
import platform
import re
import sys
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


def _parse_version_tuple(ver: str) -> tuple[tuple[int, ...], str]:
    base, _, local = ver.strip().partition("+")
    nums: list[int] = []
    for part in re.split(r"[._-]", base):
        m = re.match(r"^(\d+)", part)
        if m:
            nums.append(int(m.group(1)))
    return tuple(nums), local.lower()


def _compare_versions(lhs: str, rhs: str) -> int:
    lt, _ = _parse_version_tuple(lhs)
    rt, _ = _parse_version_tuple(rhs)
    max_len = max(len(lt), len(rt))
    lp = lt + (0,) * (max_len - len(lt))
    rp = rt + (0,) * (max_len - len(rt))
    if lp < rp:
        return -1
    if lp > rp:
        return 1
    return 0


def _spec_satisfied(version: str, spec_clause: str) -> bool:
    for raw in spec_clause.split(","):
        part = raw.strip()
        if not part:
            continue
        m = re.match(r"^(===|==|!=|>=|<=|>|<)\s*(.+)$", part)
        if not m:
            continue
        op, target = m.group(1), m.group(2).strip()
        if op == "===":
            if version != target:
                return False
        elif op == "==":
            if target.endswith(".*"):
                if not version.startswith(target[:-1]):
                    return False
            elif "+" in target:
                # Exact local-build pin must match the local suffix verbatim.
                if version.lower() != target.lower():
                    return False
            else:
                v_base = version.partition("+")[0]
                if v_base != target and _compare_versions(v_base, target) != 0:
                    return False
        elif op == "!=":
            if version.lower() == target.lower():
                return False
        elif op == ">=":
            if _compare_versions(version, target) < 0:
                return False
        elif op == "<=":
            if _compare_versions(version, target) > 0:
                return False
        elif op == ">":
            if _compare_versions(version, target) <= 0:
                return False
        elif op == "<":
            if _compare_versions(version, target) >= 0:
                return False
    return True


def _marker_active(
    marker: str,
    *,
    python_version: str | None,
    os_name: str | None = None,
) -> bool:
    if not marker.strip():
        return True
    if "extra" in marker:
        return False

    cur_sys_plat = sys.platform
    if os_name:
        low_os = os_name.lower()
        if "linux" in low_os:
            cur_sys_plat = "linux"
        elif "win" in low_os:
            cur_sys_plat = "win32"
        elif "darwin" in low_os or "mac" in low_os:
            cur_sys_plat = "darwin"

    m_plat = re.search(r"""sys_platform\s*(==|!=)\s*['"]([^'"]+)['"]""", marker)
    if m_plat:
        op, target = m_plat.group(1), m_plat.group(2).lower()
        if op == "==" and cur_sys_plat != target:
            return False
        if op == "!=" and cur_sys_plat == target:
            return False

    m_py = re.search(
        r"""python_version\s*(==|!=|>=|<=|>|<)\s*['"]([^'"]+)['"]""",
        marker,
    )
    if m_py and python_version and python_version != "unknown":
        op, target = m_py.group(1), m_py.group(2)
        py_short = ".".join(python_version.split(".")[:2])
        if not _spec_satisfied(py_short, f"{op}{target}"):
            return False
    return True


_REQ_RE = re.compile(r"^([A-Za-z0-9_.-]+)(?:\[[^\]]+\])?\s*([^;]*)?(?:;\s*(.*))?$")


def _parse_requirement(req: str) -> tuple[str, str, str] | None:
    m = _REQ_RE.match(req.strip())
    if not m:
        return None
    return normalize_pkg_name(m.group(1)), (m.group(2) or "").strip(), (m.group(3) or "").strip()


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
            key=lambda a: (a.compatible, _parse_version_tuple(a.version)[0], a.filename),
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
    queue = [normalize_pkg_name(p) for p in packages_to_install]
    seen = set(queue)
    ordered_pkgs = list(queue)

    # Expand transitive dependencies present in `available`.
    idx = 0
    while idx < len(queue):
        pkg = queue[idx]
        idx += 1
        for art in available.get(pkg, []):
            if not art.compatible:
                continue
            for raw_req in art.requires_dist:
                parsed = _parse_requirement(raw_req)
                if parsed is None:
                    continue
                dep_name, _, marker = parsed
                if not _marker_active(marker, python_version=python_version, os_name=os_name):
                    continue
                if dep_name in seen or dep_name in installed_norm:
                    continue
                if dep_name in available:
                    seen.add(dep_name)
                    queue.append(dep_name)
                    ordered_pkgs.append(dep_name)

    options: list[list[WheelArtifact]] = []
    for pkg in ordered_pkgs:
        compat = [w for w in available.get(pkg, []) if w.compatible]
        if not compat:
            all_cands = available.get(pkg, [])
            if all_cands:
                reasons = "; ".join(
                    sorted({w.incompatibility_reason or "incompatible" for w in all_cands})
                )
                return None, [f"Incompatible offline wheel(s) for '{pkg}': {reasons}"]
            return None, [f"Missing offline wheel for '{pkg}'."]
        options.append(compat)

    last_errors: list[str] = []
    chosen: dict[str, WheelArtifact] = {}

    def _dfs(pos: int) -> bool:
        nonlocal last_errors
        if pos == len(ordered_pkgs):
            errs = _check_selection_requirements(
                chosen, installed_norm, python_version=python_version, os_name=os_name
            )
            if not errs:
                return True
            last_errors = errs
            return False
        pkg = ordered_pkgs[pos]
        for cand in options[pos]:
            chosen[pkg] = cand
            if _dfs(pos + 1):
                return True
            del chosen[pkg]
        return False

    if _dfs(0):
        return dict(chosen), []
    return None, last_errors
