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


def build_subprocess_env(
    base_env: Mapping[str, str] | None = None,
    *,
    allowlist: list[str] | None = None,
    overrides: Mapping[str, str] | None = None,
    gpu_ids: list[str] | None = None,
) -> dict[str, str]:
    """Construct a minimal, allowlisted subprocess environment.

    Always preserves inherited device visibility masks (even with a custom
    allowlist) and rejects `gpu_ids` or `env_overrides` that widen or conflict
    with the inherited platform device grant.
    """
    source = os.environ if base_env is None else base_env
    allowed = tuple(allowlist) if allowlist is not None else DEFAULT_ENV_ALLOWLIST

    result: dict[str, str] = {}
    for key, value in source.items():
        if _is_allowed(key, allowed):
            result[key] = value

    # Preserve explicitly empty masks ("") as an empty grant (set()), distinct from unset keys.
    inherited_masks: dict[str, set[str]] = {
        key: set(_parse_mask(source[key]))
        for key in DEVICE_VISIBILITY_VARS
        if key in source
    }

    if gpu_ids is not None:
        requested = [str(g).strip() for g in gpu_ids if str(g).strip()]
        requested_set = set(requested)
        for key, granted_set in inherited_masks.items():
            if not requested_set.issubset(granted_set):
                raise ValueError(
                    f"Requested gpu_ids {requested} exceed inherited {key} grant "
                    f"({sorted(granted_set)})."
                )
        # ROCR_VISIBLE_DEVICES filters HSA agents first and renumbers them to 0..N-1.
        # HIP_VISIBLE_DEVICES operates in that renumbered local ordinal space.
        result["ROCR_VISIBLE_DEVICES"] = ",".join(requested)
        result["HIP_VISIBLE_DEVICES"] = ",".join(str(i) for i in range(len(requested)))

    if overrides:
        for key, value in overrides.items():
            if key in DEVICE_VISIBILITY_VARS:
                override_set = set(_parse_mask(value))
                if gpu_ids is not None:
                    req_list = [str(g).strip() for g in gpu_ids if str(g).strip()]
                    req_set = set(req_list)
                    local_ordinals = {str(i) for i in range(len(req_list))}
                    valid_override = (
                        override_set == local_ordinals
                        if key == "HIP_VISIBLE_DEVICES"
                        else override_set == req_set
                    )
                    if not valid_override:
                        expected = (
                            sorted(local_ordinals)
                            if key == "HIP_VISIBLE_DEVICES"
                            else sorted(req_set)
                        )
                        raise ValueError(
                            f"env_overrides[{key!r}] ({sorted(override_set)}) conflicts "
                            f"with effective selector set ({expected})."
                        )
                for inh_key, granted_set in inherited_masks.items():
                    if not override_set.issubset(granted_set):
                        raise ValueError(
                            f"env_overrides[{key!r}] ({sorted(override_set)}) widens "
                            f"inherited {inh_key} grant ({sorted(granted_set)})."
                        )
            result[key] = value

    return result
