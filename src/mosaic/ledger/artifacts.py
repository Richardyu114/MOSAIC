"""Atomic artifact sealing with per-file SHA256 digests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field


class SealedFile(BaseModel):
    relative_path: str
    size_bytes: int = Field(ge=0)
    sha256: str = Field(min_length=64, max_length=64)


class ArtifactManifest(BaseModel):
    schema_version: Literal[1] = 1
    run_id: str = Field(min_length=1)
    files: list[SealedFile] = Field(default_factory=list)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def seal_artifact_dir(run_id: str, directory: Path, manifest_path: Path) -> ArtifactManifest:
    """Compute SHA256 for every file under `directory` and write `manifest_path` atomically."""
    if not directory.is_dir():
        raise FileNotFoundError(f"Artifact directory does not exist: {directory}")

    files: list[SealedFile] = []
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        rel = path.relative_to(directory).as_posix()
        files.append(
            SealedFile(
                relative_path=rel,
                size_bytes=path.stat().st_size,
                sha256=sha256_file(path),
            )
        )

    manifest = ArtifactManifest(run_id=run_id, files=files)
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = manifest_path.with_suffix(manifest_path.suffix + ".tmp")
    tmp_path.write_text(
        json.dumps(manifest.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    tmp_path.replace(manifest_path)
    return manifest
