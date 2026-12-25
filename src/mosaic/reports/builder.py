"""Build offline, auto-escaped HTML reports from a single RunLedger snapshot."""

from __future__ import annotations

import json
import shutil
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import ValidationError

from mosaic.ledger.artifacts import ArtifactManifest, seal_artifact_dir, sha256_file
from mosaic.ledger.db import RunLedger
from mosaic.runtime.capabilities import RuntimeSnapshot

_TEMPLATE_DIR = Path(__file__).parent / "templates"
_OWNED_DATA_FILES = ("run.json", "events.json", "environment.json")


def _is_relative_to(path: Path, other: Path) -> bool:
    try:
        path.relative_to(other)
        return True
    except ValueError:
        return False


def _verify_prior_mosaic_ownership(out: Path) -> set[str]:
    """Verify that an existing non-empty output directory holds an unmodified MOSAIC report.

    Returns the set of data relative paths verified as owned by the prior manifest.
    Raises FileExistsError if ownership cannot be established for any file MOSAIC
    would replace or remove.
    """
    manifest_path = out / "manifest.json"
    if not manifest_path.is_file():
        raise FileExistsError(
            f"Refusing to overwrite '{out}': no prior MOSAIC manifest.json found."
        )
    try:
        prior = ArtifactManifest.model_validate_json(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError) as exc:
        raise FileExistsError(
            f"Refusing to overwrite '{out}': invalid prior MOSAIC manifest.json ({exc})."
        ) from exc

    prior_files = {f.relative_path: f.sha256 for f in prior.files}
    verified_owned: set[str] = set()
    data_dir = out / "data"
    for name in _OWNED_DATA_FILES:
        candidate = data_dir / name
        if candidate.exists():
            expected_sha = prior_files.get(name)
            if expected_sha is None:
                raise FileExistsError(
                    f"Refusing to overwrite '{candidate}': not listed in prior MOSAIC manifest.json."
                )
            if sha256_file(candidate) != expected_sha:
                raise FileExistsError(
                    f"Refusing to overwrite '{candidate}': file contents differ from prior manifest."
                )
            verified_owned.add(name)
    return verified_owned


def _validate_output_path(
    out: Path,
    *,
    overwrite: bool,
    protected_paths: list[Path],
) -> set[str]:
    for protected in protected_paths:
        resolved = protected.resolve()
        if out == resolved or _is_relative_to(resolved, out):
            raise ValueError(
                f"Output directory '{out}' overlaps protected path '{resolved}'."
            )

    if not out.exists():
        return set()
    if not out.is_dir():
        raise FileExistsError(f"Output path exists and is not a directory: {out}")
    if not any(out.iterdir()):
        return set()
    if not overwrite:
        raise FileExistsError(
            f"Output directory is not empty: {out}. "
            "Choose a new directory or pass overwrite=True."
        )
    return _verify_prior_mosaic_ownership(out)


def build_offline_report(
    ledger: RunLedger,
    run_id: str,
    output_dir: Path,
    *,
    snapshot: RuntimeSnapshot | None = None,
    overwrite: bool = False,
) -> Path:
    """Render an offline HTML report atomically from a single SQLite read snapshot.

    Refuses to write into an occupied directory unless `overwrite=True` AND the
    directory contains a valid prior MOSAIC `manifest.json` confirming ownership
    of every file being replaced or removed. Any error during overwrite restores
    all previously backed-up report files byte-for-byte.
    """
    out = Path(output_dir).resolve()
    owned_data_files = _validate_output_path(
        out,
        overwrite=overwrite,
        protected_paths=[ledger.db_path, ledger.db_path.parent],
    )

    ledger_snapshot = ledger.read_snapshot(run_id)
    run = ledger_snapshot.run
    events = ledger_snapshot.events
    last_event_seq = ledger_snapshot.last_event_seq
    effective_snapshot = (
        snapshot if snapshot is not None else ledger_snapshot.runtime_snapshot
    )
    recorded_fingerprint = (
        effective_snapshot.fingerprint
        if effective_snapshot is not None
        else run.metadata.get("env_fingerprint", "unknown")
    )
    exported_at = datetime.now(timezone.utc).isoformat()

    out.parent.mkdir(parents=True, exist_ok=True)
    staging_root = Path(
        tempfile.mkdtemp(prefix=f".{out.name}.staging-", dir=str(out.parent))
    )
    backup_root: Path | None = None

    try:
        data_dir = staging_root / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

        env = Environment(
            loader=FileSystemLoader(str(_TEMPLATE_DIR)),
            autoescape=select_autoescape(["html", "j2"]),
        )
        template = env.get_template("index.html.j2")
        html = template.render(
            run=run,
            events=events,
            last_event_seq=last_event_seq,
            snapshot=effective_snapshot,
            recorded_fingerprint=recorded_fingerprint,
            exported_at=exported_at,
        )

        (staging_root / "index.html").write_text(html, encoding="utf-8")

        run_payload = run.model_dump(mode="json")
        run_payload["last_event_seq"] = last_event_seq
        (data_dir / "run.json").write_text(
            json.dumps(run_payload, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (data_dir / "events.json").write_text(
            json.dumps(events, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        if effective_snapshot is not None:
            (data_dir / "environment.json").write_text(
                json.dumps(
                    effective_snapshot.model_dump(mode="json"),
                    indent=2,
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )

        seal_artifact_dir(run_id, data_dir, staging_root / "manifest.json")

        if not out.exists():
            staging_root.rename(out)
            return out / "index.html"

        # Back up all prior report-owned files before mutating `out` so that any
        # mid-publish I/O failure restores the previous export byte-for-byte.
        backup_root = Path(
            tempfile.mkdtemp(prefix=f".{out.name}.backup-", dir=str(out.parent))
        )
        target_data = out / "data"
        data_dir_existed = target_data.exists()
        target_data.mkdir(parents=True, exist_ok=True)

        backed_up: list[tuple[Path, Path]] = []
        newly_created: list[Path] = []
        managed_targets: list[tuple[Path | None, Path]] = [
            (
                data_dir / name if (data_dir / name).exists() else None,
                target_data / name,
            )
            for name in _OWNED_DATA_FILES
            if (data_dir / name).exists() or name in owned_data_files
        ]
        managed_targets.extend(
            [
                (staging_root / "index.html", out / "index.html"),
                (staging_root / "manifest.json", out / "manifest.json"),
            ]
        )

        for _, dest in managed_targets:
            if dest.exists():
                rel = dest.relative_to(out)
                backup_copy = backup_root / rel
                backup_copy.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest, backup_copy)
                backed_up.append((backup_copy, dest))
            else:
                newly_created.append(dest)

        try:
            for staged, dest in managed_targets:
                if staged is not None:
                    staged.replace(dest)
                elif dest.exists():
                    dest.unlink()
        except BaseException:
            for backup_copy, dest in backed_up:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup_copy, dest)
            for created in newly_created:
                if created.exists():
                    created.unlink()
            if not data_dir_existed and target_data.exists() and not any(target_data.iterdir()):
                target_data.rmdir()
            raise

        return out / "index.html"
    finally:
        if staging_root.exists():
            shutil.rmtree(staging_root)
        if backup_root is not None and backup_root.exists():
            shutil.rmtree(backup_root)
