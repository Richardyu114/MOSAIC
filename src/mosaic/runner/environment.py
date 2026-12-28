"""Environment filtering so control-plane credentials never leak to workload subprocesses."""

from __future__ import annotations

import os
from collections.abc import Mapping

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
    "ROCR_VISIBLE_DEVICES",
    "HIP_VISIBLE_DEVICES",
    "GPU_DEVICE_ORDINAL",
    "CUDA_VISIBLE_DEVICES",
    "PYTHONUNBUFFERED",
    "PYTHONNOUSERSITE",
    "PIP_NO_INPUT",
    "PIP_DISABLE_PIP_VERSION_CHECK",
)

DEFAULT_ENV_PREFIX_ALLOWLIST: tuple[str, ...] = (
    "HSA_",
    "RCCL_",
    "MIOPEN_",
    "TORCH_",
)


def _is_allowed(key: str, allowlist: tuple[str, ...]) -> bool:
    if key in allowlist:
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

    Preserves approved device visibility variables while blocking control-plane
    credentials (API keys, tokens, etc.) unless explicitly placed in `overrides`.
    """
    source = os.environ if base_env is None else base_env
    allowed = tuple(allowlist) if allowlist is not None else DEFAULT_ENV_ALLOWLIST

    result: dict[str, str] = {}
    for key, value in source.items():
        if _is_allowed(key, allowed):
            result[key] = value

    if gpu_ids:
        mask = ",".join(gpu_ids)
        result["HIP_VISIBLE_DEVICES"] = mask
        result["ROCR_VISIBLE_DEVICES"] = mask

    if overrides:
        for key, value in overrides.items():
            result[key] = value

    return result
