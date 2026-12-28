"""Environment filtering so control-plane credentials never leak to workload subprocesses."""

from __future__ import annotations

import os
from collections.abc import Mapping

DEVICE_VISIBILITY_VARS: tuple[str, ...] = (
    "ROCR_VISIBLE_DEVICES",
    "HIP_VISIBLE_DEVICES",
    "GPU_DEVICE_ORDINAL",
    "CUDA_VISIBLE_DEVICES",
)

DEFAULT_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TERM",
    "TMPDIR",
    "TEMP",
    "TMP",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "LD_LIBRARY_PATH",
    "LIBRARY_PATH",
    "ROCM_PATH",
    "ROCM_HOME",
    "HIP_PATH",
    *DEVICE_VISIBILITY_VARS,
    "PYTHONUNBUFFERED",
    "PYTHONNOUSERSITE",
)

INSTALLER_ENV_ALLOWLIST: tuple[str, ...] = (
    *DEFAULT_ENV_ALLOWLIST,
    "PIP_CONFIG_FILE",
    "PIP_NO_INDEX",
    "PIP_FIND_LINKS",
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "PIP_TRUSTED_HOST",
    "PIP_CACHE_DIR",
    "PIP_NO_INPUT",
    "PIP_DISABLE_PIP_VERSION_CHECK",
)

DEFAULT_ENV_PREFIX_ALLOWLIST: tuple[str, ...] = (
    "HSA_",
    "RCCL_",
    "MIOPEN_",
    "TORCH_",
)


def _parse_mask(raw: str) -> list[str]:
    return [tok.strip() for tok in raw.split(",") if tok.strip()]


def _is_allowed(key: str, allowlist: tuple[str, ...]) -> bool:
    if key in allowlist or key in DEVICE_VISIBILITY_VARS:
        return True
    return any(key.startswith(prefix) for prefix in DEFAULT_ENV_PREFIX_ALLOWLIST)


def _resolve_inherited_effective_grant(
    source: Mapping[str, str],
) -> tuple[bool, set[str]]:
    """Resolve inherited ROCr/HIP visibility masks into one physical selector set.

    Returns `(has_grant, effective_selectors)`. Explicitly empty masks produce
    `(True, set())`. When both `ROCR_VISIBLE_DEVICES` and `HIP_VISIBLE_DEVICES`
    are set, `HIP_VISIBLE_DEVICES` is interpreted as local ordinals into the
    filtered `ROCR_VISIBLE_DEVICES` list.
    """
    # An explicitly empty platform mask is a denial, even alongside another mask.
    masks = {key: _parse_mask(source[key]) for key in DEVICE_VISIBILITY_VARS if key in source}
    if not masks:
        return False, set()
    if any(not mask for mask in masks.values()):
        return True, set()

    rocr = masks.get("ROCR_VISIBLE_DEVICES")
    # HIP falls back to CUDA_VISIBLE_DEVICES when its own mask is absent.
    local = masks.get("HIP_VISIBLE_DEVICES", masks.get("CUDA_VISIBLE_DEVICES"))
    if rocr is None or local is None:
        return True, set(rocr or local or masks["GPU_DEVICE_ORDINAL"])

    resolved: set[str] = set()
    for tok in local:
        idx = int(tok) if tok.isascii() and tok.isdigit() else -1
        if not 0 <= idx < len(rocr) or str(idx) != tok:
            raise ValueError(f"Invalid local device ordinal {tok!r} for ROCR mask {rocr}.")
        resolved.add(rocr[idx])
    return True, resolved


def build_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    *,
    allowlist: list[str] | None = None,
    overrides: Mapping[str, str] | None = None,
    gpu_ids: list[str] | None = None,
) -> dict[str, str]:
    """Construct a minimal, allowlisted subprocess environment.

    Always preserves inherited device visibility masks (even with a custom
    allowlist), composes inherited ROCr->HIP masks into one effective selector
    set before checking `gpu_ids`, and validates overrides against the composed
    result (local ordinals for `HIP_VISIBLE_DEVICES`, physical selectors for
    `ROCR_VISIBLE_DEVICES`).
    """
    source = os.environ if base_env is None else base_env
    allowed = tuple(allowlist) if allowlist is not None else DEFAULT_ENV_ALLOWLIST

    result: dict[str, str] = {}
    for key, value in source.items():
        if _is_allowed(key, allowed):
            result[key] = value

    changes = {
        key: value for key, value in (overrides or {}).items() if key in DEVICE_VISIBILITY_VARS
    }
    if overrides:
        result.update(overrides)
    if gpu_ids is None and not changes:
        return result

    has_grant, effective_grant = _resolve_inherited_effective_grant(source)
    # Keep the platform's independent ordinal cap out of the HIP index mapping.
    if "GPU_DEVICE_ORDINAL" in source:
        effective_grant.intersection_update(_parse_mask(source["GPU_DEVICE_ORDINAL"]))

    if gpu_ids is not None:
        req_list = [str(g).strip() for g in gpu_ids]
        req_set = set(req_list)
        if (
            not req_list
            or len(req_set) != len(req_list)
            or any(not g or "," in g for g in req_list)
        ):
            raise ValueError("Expected distinct, nonempty GPU selectors.")
        if has_grant and not req_set.issubset(effective_grant):
            raise ValueError(
                f"Requested gpu_ids {req_list} exceed inherited effective device grant "
                f"({sorted(effective_grant)})."
            )
        # ROCR_VISIBLE_DEVICES filters HSA agents first and renumbers them to 0..N-1.
        # HIP_VISIBLE_DEVICES operates in that renumbered local ordinal space.
        local_ordinals = [str(i) for i in range(len(req_list))]
        for key, value in changes.items():
            expected = local_ordinals if key == "HIP_VISIBLE_DEVICES" else req_list
            if _parse_mask(value) != expected:
                raise ValueError(
                    f"env_overrides[{key!r}] conflicts with leased selectors {expected}."
                )
        result["ROCR_VISIBLE_DEVICES"] = ",".join(req_list)
        result["HIP_VISIBLE_DEVICES"] = ",".join(local_ordinals)
    elif has_grant:
        # Overrides may change both layers. Resolve the complete child environment
        # before comparing physical selectors, regardless of override order.
        _, child_grant = _resolve_inherited_effective_grant(result)
        if not child_grant.issubset(effective_grant):
            raise ValueError(
                f"env_overrides widens inherited effective device grant {sorted(effective_grant)}."
            )
        for key, value in changes.items():
            if value == source.get(key):
                continue
            tokens = set(_parse_mask(value))
            if not tokens or not effective_grant:
                raise ValueError(f"env_overrides[{key!r}] clears or widens inherited device grant.")
            if key in ("ROCR_VISIBLE_DEVICES", "GPU_DEVICE_ORDINAL"):
                if not tokens.issubset(effective_grant):
                    raise ValueError(f"env_overrides[{key!r}] widens inherited device grant.")

    return result
