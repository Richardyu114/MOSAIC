"""Foreground in-container Worker for checkpointed step execution and recovery.

Explicitly foreground-only in B3: does not claim detached survival after terminal
exit without a verified external supervisor. Never kills or operates on PIDs from
previous crashes, preserves suspicious locks, rejects stale worker generations,
and reconciles committed lease outcomes idempotently.
"""

from __future__ import annotations

import threading
import uuid
from typing import Literal

from pydantic import BaseModel, Field

from mosaic.domain.states import RunOutcome, RunState, StopReason
from mosaic.ledger.db import RunLedger, RunRecord
from mosaic.runner.leases import (
    AllocationLeaseStore,
    DeviceIdentity,
    LeaseState,
    run_with_lease,
)
from mosaic.runner.local import LocalProcessRunner
from mosaic.runner.models import ExecutionRequest, ExecutionStatus


class StepSpec(BaseModel):
    schema_version: Literal[1] = 1
    step_id: str = Field(min_length=1)
    request: ExecutionRequest
    devices: list[DeviceIdentity] = Field(default_factory=list)


class WorkerOutcome(BaseModel):
    run: RunRecord
    sealed_steps: list[str]
    reconciled_leases: int = 0
    total_gpu_seconds: float = 0.0
    detached_supported: bool = False


class ForegroundWorker:
    """Executes checkpointed steps in the foreground with strict generation checks."""

    def __init__(
        self,
        *,
        ledger: RunLedger,
        runner: LocalProcessRunner,
        lease_store: AllocationLeaseStore | None = None,
    ) -> None:
        self._ledger = ledger
        self._runner = runner
        self._lease_store = lease_store

    @staticmethod
    def supports_detach() -> tuple[bool, str]:
        return (
            False,
            "Foreground-only mode: no verified detached supervisor is configured in this container.",
        )

    def reconcile_released_leases(
        self,
        run_id: str,
        *,
        allocation_id: str,
    ) -> int:
        """Idempotently replay terminal lease records from `resources.db` into the project ledger.

        Never modifies active or quarantined locks and never double-charges `gpu_seconds`.
        """
        if self._lease_store is None:
            return 0
        rows = self._lease_store._conn.execute(
            """
            SELECT * FROM leases
            WHERE allocation_id = ? AND run_id = ?
              AND state IN (?, ?)
            ORDER BY acquired_epoch ASC
            """,
            (
                allocation_id,
                run_id,
                LeaseState.RELEASED.value,
                LeaseState.QUARANTINED.value,
            ),
        ).fetchall()
        reconciled = 0
        for row in rows:
            event_type = (
                "lease_released"
                if row["state"] == LeaseState.RELEASED.value
                else "lease_quarantined"
            )
            import json

            self._ledger.record_lease_event(
                run_id=run_id,
                attempt_id=str(row["attempt_id"]),
                lease_id=str(row["lease_id"]),
                allocation_id=allocation_id,
                event_type=event_type,
                worker_generation=int(row["worker_generation"]),
                device_ids=json.loads(row["device_ids_json"]),
                gpu_seconds=float(row["gpu_seconds"]),
                reason=row["release_reason"],
            )
            reconciled += 1
        return reconciled

    def recover_run(
        self,
        run_id: str,
        *,
        expected_generation: int,
        allocation_id: str | None = None,
    ) -> tuple[RunRecord, int]:
        """Atomically claim a new worker generation and reconcile already-terminal leases.

        Leaves any ACTIVE or QUARANTINED locks untouched for manual inspection rather
        than operating on stale PIDs from a prior process.
        """
        claimed = self._ledger.claim_generation(
            run_id,
            expected_generation=expected_generation,
            target_state=RunState.RECOVERING,
            phase="recovering",
        )
        reconciled = 0
        if allocation_id is not None and self._lease_store is not None:
            reconciled = self.reconcile_released_leases(
                run_id, allocation_id=allocation_id
            )
        resumed = self._ledger.transition_run(
            run_id,
            RunState.RUNNING,
            phase="resuming",
            expected_state=RunState.RECOVERING,
            expected_generation=claimed.generation,
            bump_generation=False,
        )
        return resumed, reconciled

    def run_steps(
        self,
        run_id: str,
        steps: list[StepSpec],
        *,
        allocation_id: str,
        project_id: str,
        worker_generation: int | None = None,
        pause_event: threading.Event | None = None,
        stop_event: threading.Event | None = None,
        cancel_event: threading.Event | None = None,
        ttl_seconds: float | None = None,
    ) -> WorkerOutcome:
        """Execute unsealed steps sequentially, honoring pause/stop and generation guards."""
        run = self._ledger.get_run(run_id)
        if run.state == RunState.PLANNED:
            run = self._ledger.transition_run(
                run_id,
                RunState.RUNNING,
                phase="starting",
                expected_state=RunState.PLANNED,
                expected_generation=worker_generation or run.generation,
            )
        elif run.state == RunState.PAUSED:
            claimed = self._ledger.claim_generation(
                run_id,
                expected_generation=worker_generation or run.generation,
                expected_state=RunState.PAUSED,
                target_state=RunState.RECOVERING,
                phase="resuming",
            )
            run = self._ledger.transition_run(
                run_id,
                RunState.RUNNING,
                phase="resuming",
                expected_state=RunState.RECOVERING,
                expected_generation=claimed.generation,
                bump_generation=False,
            )

        gen = worker_generation if worker_generation is not None else run.generation
        if run.generation != gen:
            # Always keep in sync when resuming from PAUSED claimed a fresh generation.
            if run.state == RunState.RUNNING and worker_generation is not None:
                gen = run.generation

        sealed = self._ledger.get_sealed_step_ids(run_id)
        for step in steps:
            if step.step_id in sealed:
                continue

            if stop_event is not None and stop_event.is_set():
                run = self._ledger.transition_run(
                    run_id,
                    RunState.STOPPED,
                    phase="stopped",
                    stop_reason=StopReason.CANCELLED,
                    outcome=RunOutcome.STOPPED,
                    expected_generation=gen,
                )
                return self._build_outcome(run)

            if pause_event is not None and pause_event.is_set():
                run = self._ledger.transition_run(
                    run_id,
                    RunState.PAUSING,
                    phase=step.step_id,
                    expected_generation=gen,
                )
                run = self._ledger.transition_run(
                    run_id,
                    RunState.PAUSED,
                    phase=step.step_id,
                    expected_generation=gen,
                )
                return self._build_outcome(run)

            attempt_id = f"{step.step_id}-g{gen}-{uuid.uuid4().hex[:8]}"
            self._ledger.start_attempt(
                run_id,
                attempt_id,
                step.step_id,
                worker_generation=gen,
            )

            # Bridge pause/stop/cancel events into a single per-step cancel_event.
            step_cancel = threading.Event()
            stop_watcher = threading.Event()

            def _watch_signals() -> None:
                while not stop_watcher.wait(0.02):
                    if (
                        (cancel_event is not None and cancel_event.is_set())
                        or (pause_event is not None and pause_event.is_set())
                        or (stop_event is not None and stop_event.is_set())
                    ):
                        step_cancel.set()
                        break

            watcher = threading.Thread(target=_watch_signals, daemon=True)
            watcher.start()
            gpu_seconds = 0.0
            try:
                if step.devices and self._lease_store is not None:
                    res, lease = run_with_lease(
                        runner=self._runner,
                        lease_store=self._lease_store,
                        ledger=self._ledger,
                        request=step.request,
                        allocation_id=allocation_id,
                        project_id=project_id,
                        run_id=run_id,
                        attempt_id=attempt_id,
                        worker_generation=gen,
                        devices=step.devices,
                        ttl_seconds=ttl_seconds,
                        cancel_event=step_cancel,
                    )
                    gpu_seconds = lease.gpu_seconds
                else:
                    res = self._runner.run(step.request, cancel_event=step_cancel)
            finally:
                stop_watcher.set()
                watcher.join(timeout=2.0)

            if not res.cleaned_up:
                self._ledger.finish_attempt(
                    run_id,
                    attempt_id,
                    worker_generation=gen,
                    status="quarantined",
                    exit_reason="cleanup_unconfirmed",
                    gpu_seconds=gpu_seconds,
                )
                run = self._ledger.transition_run(
                    run_id,
                    RunState.STOPPED,
                    phase=step.step_id,
                    stop_reason=StopReason.RISK_STOP,
                    outcome=RunOutcome.STOPPED,
                    expected_generation=gen,
                )
                return self._build_outcome(run)

            if res.status == ExecutionStatus.CANCELLED:
                if stop_event is not None and stop_event.is_set():
                    self._ledger.finish_attempt(
                        run_id,
                        attempt_id,
                        worker_generation=gen,
                        status="stopped",
                        exit_reason="cancelled",
                        gpu_seconds=gpu_seconds,
                    )
                    run = self._ledger.transition_run(
                        run_id,
                        RunState.STOPPED,
                        phase=step.step_id,
                        stop_reason=StopReason.CANCELLED,
                        outcome=RunOutcome.STOPPED,
                        expected_generation=gen,
                    )
                    return self._build_outcome(run)
                if pause_event is not None and pause_event.is_set():
                    self._ledger.finish_attempt(
                        run_id,
                        attempt_id,
                        worker_generation=gen,
                        status="paused",
                        exit_reason="pause_requested",
                        gpu_seconds=gpu_seconds,
                    )
                    run = self._ledger.transition_run(
                        run_id,
                        RunState.PAUSING,
                        phase=step.step_id,
                        expected_generation=gen,
                    )
                    run = self._ledger.transition_run(
                        run_id,
                        RunState.PAUSED,
                        phase=step.step_id,
                        expected_generation=gen,
                    )
                    return self._build_outcome(run)

            if res.status != ExecutionStatus.SUCCEEDED:
                self._ledger.finish_attempt(
                    run_id,
                    attempt_id,
                    worker_generation=gen,
                    status="failed",
                    exit_reason=res.status.value,
                    gpu_seconds=gpu_seconds,
                )
                run = self._ledger.transition_run(
                    run_id,
                    RunState.FAILED,
                    phase=step.step_id,
                    outcome=RunOutcome.FAILED,
                    expected_generation=gen,
                )
                return self._build_outcome(run)

            self._ledger.finish_attempt(
                run_id,
                attempt_id,
                worker_generation=gen,
                status="succeeded",
                exit_reason="ok",
                gpu_seconds=gpu_seconds,
            )
            self._ledger.seal_checkpoint(
                run_id,
                step.step_id,
                attempt_id,
                worker_generation=gen,
                state={"stdout_tail": res.stdout_tail, "gpu_seconds": gpu_seconds},
            )
            sealed.add(step.step_id)

        run = self._ledger.transition_run(
            run_id,
            RunState.FINALIZING,
            phase="finalizing",
            expected_generation=gen,
        )
        run = self._ledger.transition_run(
            run_id,
            RunState.SUCCEEDED,
            phase="done",
            outcome=RunOutcome.BASELINE_ONLY,
            expected_generation=gen,
        )
        return self._build_outcome(run)

    def _build_outcome(self, run: RunRecord) -> WorkerOutcome:
        return WorkerOutcome(
            run=run,
            sealed_steps=sorted(self._ledger.get_sealed_step_ids(run.run_id)),
            total_gpu_seconds=self._ledger.total_gpu_seconds(run.run_id),
            detached_supported=False,
        )
