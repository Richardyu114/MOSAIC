"""Foreground in-container Worker for checkpointed step execution and recovery.

Explicitly foreground-only in B3: does not claim detached survival after terminal
exit without a verified external supervisor. Rejects stale callers and non-runnable
states before dispatch, reserves steps atomically, consumes durable control requests
from the ledger, requires leases for all GPU work, commits attempt success and
checkpoints atomically, closes attempts on all exceptions, reconciles only this
project's leases (including prior allocations), and never operates on stale PIDs.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Literal

from pydantic import BaseModel, Field

from mosaic.domain.states import RunOutcome, RunState, StopReason
from mosaic.ledger.db import (
    RunLedger,
    RunRecord,
    StaleStateError,
    StepAlreadyCompleteError,
)
from mosaic.runner.leases import (
    AllocationLeaseStore,
    DeviceIdentity,
    LeaseConflictError,
    LeaseOwnershipError,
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
        project_id: str,
        allocation_id: str | None = None,
    ) -> int:
        """Idempotently replay terminal leases belonging ONLY to `(project_id, run_id)`.

        When `allocation_id` is None, reconciles committed terminal charges across
        prior allocations as well (e.g., after a container rebuild). Returns the
        count of *newly inserted* repair events (0 on a repeat pass).
        """
        if self._lease_store is None:
            return 0
        terminal_leases = self._lease_store.list_terminal_leases_for_run(
            project_id, run_id, allocation_id=allocation_id
        )
        repaired = 0
        for lease in terminal_leases:
            event_type = (
                "lease_released"
                if lease.state == LeaseState.RELEASED
                else "lease_quarantined"
            )
            inserted = self._ledger.record_lease_event(
                run_id=run_id,
                attempt_id=lease.attempt_id,
                lease_id=lease.lease_id,
                allocation_id=lease.allocation_id,
                event_type=event_type,
                worker_generation=lease.worker_generation,
                device_ids=lease.device_ids,
                gpu_seconds=lease.gpu_seconds,
                reason=lease.release_reason,
            )
            if inserted:
                repaired += 1
        return repaired

    def recover_run(
        self,
        run_id: str,
        *,
        expected_generation: int,
        project_id: str | None = None,
        allocation_id: str | None = None,
    ) -> tuple[RunRecord, int]:
        """Atomically claim a new worker generation and reconcile this project's terminal leases.

        Refuses takeover if a live active lease (unexpired heartbeat) still exists
        for `(project_id, run_id)`. Preserves suspicious locks untouched and never
        operates on stale PIDs from a prior process.
        """
        if self._lease_store is not None and project_id is not None:
            active = self._lease_store.list_active_leases_for_run(project_id, run_id)
            now = time.time()
            for lease in active:
                if lease.expires_at_epoch is None or lease.expires_at_epoch > now:
                    raise LeaseOwnershipError(
                        f"Cannot recover run '{run_id}': active lease '{lease.lease_id}' "
                        "may still be owned by a live worker (heartbeat not expired)."
                    )

        claimed = self._ledger.claim_generation(
            run_id,
            expected_generation=expected_generation,
            target_state=RunState.RECOVERING,
            phase="recovering",
        )
        reconciled = 0
        if self._lease_store is not None and project_id is not None:
            reconciled = self.reconcile_released_leases(
                run_id, project_id=project_id, allocation_id=None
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

    def _consume_pending_control_requests(
        self,
        run_id: str,
        *,
        generation: int,
    ) -> tuple[str | None, list[str]]:
        """Return `(action, request_ids)` for any pending pause/stop control requests."""
        pending = self._ledger.list_pending_control_requests(run_id)
        if not pending:
            return None, []
        stop_ids = [r["request_id"] for r in pending if r["action"] == "stop"]
        if stop_ids:
            return "stop", stop_ids
        pause_ids = [r["request_id"] for r in pending if r["action"] == "pause"]
        if pause_ids:
            return "pause", pause_ids
        return None, []

    def _mark_requests_completed(
        self,
        request_ids: list[str],
        *,
        generation: int,
        outcome: str,
    ) -> None:
        for req_id in request_ids:
            self._ledger.complete_control_request(
                req_id,
                worker_generation=generation,
                outcome=outcome,
            )

    def _validate_gpu_intent(self, step: StepSpec) -> None:
        if step.devices and self._lease_store is None:
            raise LeaseOwnershipError(
                f"Step '{step.step_id}' requests GPU devices but no AllocationLeaseStore is configured."
            )
        if step.request.resources.gpu_ids and not step.devices:
            raise LeaseOwnershipError(
                f"Step '{step.step_id}' sets request.resources.gpu_ids without verified lease devices; "
                "direct runner dispatch is reserved for CPU-only work."
            )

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
        """Execute unsealed steps sequentially, honoring durable controls and generation guards."""
        run = self._ledger.get_run(run_id)

        # Reject stale callers immediately — never silently adopt a newer owner's generation.
        if worker_generation is not None and worker_generation != run.generation:
            raise StaleStateError(
                f"Stale worker_generation for run '{run_id}': "
                f"expected {run.generation}, caller supplied {worker_generation}."
            )

        # Reject non-runnable states before creating any attempt or launching any process.
        if run.state == RunState.PLANNED:
            run = self._ledger.transition_run(
                run_id,
                RunState.RUNNING,
                phase="starting",
                expected_state=RunState.PLANNED,
                expected_generation=run.generation,
            )
            gen = run.generation
        elif run.state == RunState.PAUSED:
            claimed = self._ledger.claim_generation(
                run_id,
                expected_generation=run.generation,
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
            gen = run.generation
        elif run.state == RunState.RUNNING:
            gen = run.generation
        else:
            raise StaleStateError(
                f"Run '{run_id}' is in non-runnable state '{run.state.value}'."
            )

        sealed = self._ledger.get_sealed_step_ids(run_id)
        for step in steps:
            if step.step_id in sealed:
                continue

            # Synchronously check durable control requests and in-memory signals BEFORE dispatch.
            db_action, db_req_ids = self._consume_pending_control_requests(
                run_id, generation=gen
            )
            if db_action == "stop" or (stop_event is not None and stop_event.is_set()):
                run = self._ledger.transition_run(
                    run_id,
                    RunState.STOPPED,
                    phase="stopped",
                    stop_reason=StopReason.CANCELLED,
                    outcome=RunOutcome.STOPPED,
                    expected_generation=gen,
                )
                self._mark_requests_completed(db_req_ids, generation=gen, outcome="stopped")
                return self._build_outcome(run)

            if cancel_event is not None and cancel_event.is_set():
                run = self._ledger.transition_run(
                    run_id,
                    RunState.STOPPED,
                    phase="stopped",
                    stop_reason=StopReason.CANCELLED,
                    outcome=RunOutcome.STOPPED,
                    expected_generation=gen,
                )
                return self._build_outcome(run)

            if db_action == "pause" or (pause_event is not None and pause_event.is_set()):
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
                self._mark_requests_completed(db_req_ids, generation=gen, outcome="paused")
                return self._build_outcome(run)

            # Enforce leasing for all GPU requests before reserving an attempt.
            self._validate_gpu_intent(step)

            attempt_id = f"{step.step_id}-g{gen}-{uuid.uuid4().hex[:8]}"
            try:
                self._ledger.start_attempt(
                    run_id,
                    attempt_id,
                    step.step_id,
                    worker_generation=gen,
                    require_state=RunState.RUNNING,
                )
            except StepAlreadyCompleteError:
                sealed.add(step.step_id)
                continue

            step_cancel = threading.Event()
            stop_watcher = threading.Event()
            watched_action: list[str] = []
            watched_req_ids: list[str] = []
            db_path = self._ledger.db_path

            def _watch_signals() -> None:
                try:
                    with RunLedger(db_path) as poll_ledger:
                        while not stop_watcher.wait(0.02):
                            if stop_event is not None and stop_event.is_set():
                                watched_action.append("stop")
                                step_cancel.set()
                                break
                            if cancel_event is not None and cancel_event.is_set():
                                watched_action.append("cancel")
                                step_cancel.set()
                                break
                            if pause_event is not None and pause_event.is_set():
                                watched_action.append("pause")
                                step_cancel.set()
                                break
                            pending = poll_ledger.list_pending_control_requests(run_id)
                            if pending:
                                stop_ids = [r["request_id"] for r in pending if r["action"] == "stop"]
                                pause_ids = [r["request_id"] for r in pending if r["action"] == "pause"]
                                if stop_ids:
                                    watched_action.append("stop")
                                    watched_req_ids.extend(stop_ids)
                                    step_cancel.set()
                                    break
                                if pause_ids:
                                    watched_action.append("pause")
                                    watched_req_ids.extend(pause_ids)
                                    step_cancel.set()
                                    break
                except Exception:
                    pass

            watcher = threading.Thread(target=_watch_signals, daemon=True)
            gpu_seconds = 0.0
            try:
                watcher.start()
                if step.devices:
                    assert self._lease_store is not None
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
            except BaseException as exc:
                stop_watcher.set()
                if watcher.is_alive():
                    watcher.join(timeout=2.0)
                status = "busy" if isinstance(exc, LeaseConflictError) else "failed"
                try:
                    self._ledger.finish_attempt(
                        run_id,
                        attempt_id,
                        worker_generation=gen,
                        status=status,
                        exit_reason=type(exc).__name__,
                        gpu_seconds=gpu_seconds,
                    )
                except Exception:
                    pass
                raise
            finally:
                stop_watcher.set()
                if watcher.is_alive():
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
                act = watched_action[0] if watched_action else (
                    "stop" if (stop_event is not None and stop_event.is_set())
                    else "pause" if (pause_event is not None and pause_event.is_set())
                    else "cancel"
                )
                if act in {"stop", "cancel"}:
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
                    self._mark_requests_completed(
                        watched_req_ids, generation=gen, outcome="stopped"
                    )
                    return self._build_outcome(run)
                if act == "pause":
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
                    self._mark_requests_completed(
                        watched_req_ids, generation=gen, outcome="paused"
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

            # Atomically commit succeeded attempt + checkpoint + both events in ONE transaction.
            self._ledger.complete_step_attempt(
                run_id,
                step.step_id,
                attempt_id,
                worker_generation=gen,
                gpu_seconds=gpu_seconds,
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
