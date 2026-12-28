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
    has_rocr = "ROCR_VISIBLE_DEVICES" in source
    has_hip = "HIP_VISIBLE_DEVICES" in source

    if has_rocr:
        rocr_list = _parse_mask(source["ROCR_VISIBLE_DEVICES"])
        if has_hip:
            hip_list = _parse_mask(source["HIP_VISIBLE_DEVICES"])
            resolved: set[str] = set()
            for tok in hip_list:
                if not tok.isdigit():
                    raise ValueError(
                        f"Ambiguous inherited HIP_VISIBLE_DEVICES token {tok!r} "
                        f"combined with ROCR_VISIBLE_DEVICES={rocr_list}."
                    )
                idx = int(tok)
                if idx < 0 or idx >= len(rocr_list):
                    # Out-of-range HIP ordinal selects nothing.
                    continue
                resolved.add(rocr_list[idx])
            return True, resolved
        return True, set(rocr_list)

    if has_hip:
        return True, set(_parse_mask(source["HIP_VISIBLE_DEVICES"]))

    for extra_key in ("GPU_DEVICE_ORDINAL", "CUDA_VISIBLE_DEVICES"):
        if extra_key in source:
            return True, set(_parse_mask(source[extra_key]))

    return False, set()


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

    has_grant, effective_grant = _resolve_inherited_effective_grant(source)

    req_list: list[str] | None = None
    local_ordinals: set[str] = set()
    if gpu_ids is not None:
        req_list = [str(g).strip() for g in gpu_ids if str(g).strip()]
        req_set = set(req_list)
        if has_grant and not req_set.issubset(effective_grant):
            raise ValueError(
                f"Requested gpu_ids {req_list} exceed inherited effective device grant "
                f"({sorted(effective_grant)})."
            )
        # ROCR_VISIBLE_DEVICES filters HSA agents first and renumbers them to 0..N-1.
        # HIP_VISIBLE_DEVICES operates in that renumbered local ordinal space.
        local_ordinals = {str(i) for i in range(len(req_list))}
        result["ROCR_VISIBLE_DEVICES"] = ",".join(req_list)
        result["HIP_VISIBLE_DEVICES"] = ",".join(str(i) for i in range(len(req_list)))

    if overrides:
        for key, value in overrides.items():
            if key in DEVICE_VISIBILITY_VARS:
                override_set = set(_parse_mask(value))
                if req_list is not None:
                    req_set = set(req_list)
                    if key == "HIP_VISIBLE_DEVICES":
                        if override_set != local_ordinals:
                            raise ValueError(
                                f"env_overrides[{key!r}] ({sorted(override_set)}) conflicts "
                                f"with composed local HIP ordinals ({sorted(local_ordinals)})."
                            )
                    else:
                        if override_set != req_set:
                            raise ValueError(
                                f"env_overrides[{key!r}] ({sorted(override_set)}) conflicts "
                                f"with effective selector set ({sorted(req_set)})."
                            )
                elif has_grant and not override_set.issubset(effective_grant):
                    raise ValueError(
                        f"env_overrides[{key!r}] ({sorted(override_set)}) widens "
                        f"inherited effective device grant ({sorted(effective_grant)})."
                    )
            result[key] = value

    return result
