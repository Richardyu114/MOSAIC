"""Foreground in-container Worker for checkpointed step execution and recovery.

Explicitly foreground-only in B3: does not claim detached survival after terminal
exit without a verified external supervisor. Rejects stale callers, non-runnable
states, and concurrent executors; requires leases for all GPU selectors/masks;
preserves quarantine and AWAIT_APPROVAL on recovery; reconciles abandoned attempts
and only this project's terminal leases; and polls durable controls reliably.
"""

from __future__ import annotations

import sqlite3
import threading
import uuid
from typing import Literal

from pydantic import BaseModel, Field

from mosaic.domain.states import RunOutcome, RunState, StopReason
from mosaic.ledger.db import (
    PendingControlRequestError,
    RunLedger,
    RunRecord,
    StaleStateError,
    StepAlreadyCompleteError,
)
from mosaic.runner.environment import DEVICE_VISIBILITY_VARS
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
        """Idempotently replay terminal leases belonging ONLY to `(project_id, run_id)`."""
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
        confirm_prior_owner_gone: bool = False,
    ) -> tuple[RunRecord, int]:
        """Atomically claim a new worker generation and reconcile attempts/leases.

        - Requires `project_id` when a `lease_store` is attached so active-lease
          checks and charge replay can never be skipped.
        - Refuses takeover while any active lease exists (even if heartbeat expired)
          or while any `running` attempt exists, unless `confirm_prior_owner_gone=True`
          is explicitly supplied after external verification.
        - Marks abandoned `running` attempts from prior generations as `interrupted`.
        - Preserves `AWAIT_APPROVAL` if approval was pending before recovery.
        """
        if self._lease_store is not None and not project_id:
            raise LeaseOwnershipError(
                f"Cannot recover run '{run_id}' with a lease_store without project_id."
            )

        pre_run = self._ledger.get_run(run_id)
        if self._ledger.has_active_executor(run_id) and not confirm_prior_owner_gone:
            raise LeaseOwnershipError(
                f"Cannot recover run '{run_id}': an active executor currently owns it "
                "(confirm prior owner is gone before takeover)."
            )
        if self._lease_store is not None and project_id is not None:
            active_leases = self._lease_store.list_active_leases_for_run(project_id, run_id)
            if active_leases and not confirm_prior_owner_gone:
                raise LeaseOwnershipError(
                    f"Cannot recover run '{run_id}': active lease '{active_leases[0].lease_id}' "
                    "still exists (confirm prior owner is gone before takeover)."
                )

        if self._ledger.has_running_attempts(run_id) and not confirm_prior_owner_gone:
            raise LeaseOwnershipError(
                f"Cannot recover run '{run_id}': an unfinished running attempt exists "
                "(confirm prior owner is gone before takeover)."
            )

        claimed = self._ledger.claim_generation(
            run_id,
            expected_generation=expected_generation,
            target_state=RunState.RECOVERING,
            phase="recovering",
            allow_active_executor=confirm_prior_owner_gone,
        )
        reconciled = 0
        attempt_gpu_secs: dict[str, float] = {}
        if self._lease_store is not None and project_id is not None:
            reconciled = self.reconcile_released_leases(
                run_id, project_id=project_id, allocation_id=None
            )
            for lease in self._lease_store.list_terminal_leases_for_run(project_id, run_id):
                attempt_gpu_secs[lease.attempt_id] = (
                    attempt_gpu_secs.get(lease.attempt_id, 0.0) + lease.gpu_seconds
                )

        # Finalize abandoned attempts from prior generations preserving committed GPU charges.
        self._ledger.interrupt_running_attempts(
            run_id,
            worker_generation=claimed.generation,
            reason="interrupted_before_recovery",
            attempt_gpu_seconds=attempt_gpu_secs,
        )

        # Preserve outstanding approval across single AND interrupted repeated recoveries.
        effective_pre_state = (
            self._ledger.get_pre_recovery_state(run_id) or pre_run.state
        )
        if effective_pre_state == RunState.AWAIT_APPROVAL:
            target = RunState.AWAIT_APPROVAL
            phase = "await_approval"
        else:
            target = RunState.RUNNING
            phase = "resuming"

        resumed = self._ledger.transition_run(
            run_id,
            target,
            phase=phase,
            expected_state=RunState.RECOVERING,
            expected_generation=claimed.generation,
            bump_generation=False,
        )
        return resumed, reconciled

    def _consume_pending_control_requests(
        self,
        run_id: str,
    ) -> tuple[str | None, list[str], list[str]]:
        """Return `(action, applied_ids, superseded_ids)` for pending control requests."""
        pending = self._ledger.list_pending_control_requests(run_id)
        if not pending:
            return None, [], []
        stop_ids = [r["request_id"] for r in pending if r["action"] == "stop"]
        pause_ids = [r["request_id"] for r in pending if r["action"] == "pause"]
        if stop_ids:
            return "stop", stop_ids, pause_ids
        if pause_ids:
            return "pause", pause_ids, []
        return None, [], []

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
        override_masks = [
            key
            for key in step.request.env_overrides
            if key in DEVICE_VISIBILITY_VARS
        ]
        if override_masks and not step.devices:
            raise LeaseOwnershipError(
                f"Step '{step.step_id}' sets device visibility overrides ({', '.join(sorted(override_masks))}) "
                "without verified lease devices; direct runner dispatch is reserved for CPU-only work."
            )

    def _lookup_attempt_lease(
        self,
        project_id: str,
        run_id: str,
        attempt_id: str,
    ) -> tuple[float, bool]:
        """Return `(gpu_seconds, is_quarantined)` for `attempt_id` from the lease store."""
        if self._lease_store is None:
            return 0.0, False
        for lease in self._lease_store.list_terminal_leases_for_run(project_id, run_id):
            if lease.attempt_id == attempt_id:
                return lease.gpu_seconds, lease.state == LeaseState.QUARANTINED
        return 0.0, False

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
        """Execute unsealed steps sequentially under single-executor ownership."""
        run = self._ledger.get_run(run_id)

        if worker_generation is not None and worker_generation != run.generation:
            raise StaleStateError(
                f"Stale worker_generation for run '{run_id}': "
                f"expected {run.generation}, caller supplied {worker_generation}."
            )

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

        executor_id = f"exec-{uuid.uuid4().hex[:12]}"
        self._ledger.acquire_executor(run_id, executor_id=executor_id, expected_generation=gen)
        try:
            # Fail closed with RISK_STOP if any unresolved quarantined lease exists for this run
            # (e.g., if a previous RISK_STOP write failed due to a DB error/trigger).
            if self._lease_store is not None:
                prior_q = [
                    l for l in self._lease_store.list_terminal_leases_for_run(project_id, run_id)
                    if l.state == LeaseState.QUARANTINED
                ]
                if prior_q:
                    run = self._ledger.transition_run(
                        run_id,
                        RunState.STOPPED,
                        phase="quarantined",
                        stop_reason=StopReason.RISK_STOP,
                        outcome=RunOutcome.STOPPED,
                        expected_generation=gen,
                    )
                    return self._build_outcome(run)

            sealed = self._ledger.get_sealed_step_ids(run_id)
            for step in steps:
                if step.step_id in sealed:
                    continue

                db_action, db_req_ids, db_superseded_ids = self._consume_pending_control_requests(run_id)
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
                    self._mark_requests_completed(
                        db_superseded_ids, generation=gen, outcome="superseded_by_stop"
                    )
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

                # Recheck durable control requests synchronously AFTER reservation, BEFORE spawn.
                db_action, db_req_ids, db_superseded_ids = self._consume_pending_control_requests(run_id)
                if db_action in {"stop", "pause"}:
                    att_status = "stopped" if db_action == "stop" else "paused"
                    self._ledger.finish_attempt(
                        run_id,
                        attempt_id,
                        worker_generation=gen,
                        status=att_status,
                        exit_reason=f"{db_action}_before_launch",
                    )
                    if db_action == "stop":
                        run = self._ledger.transition_run(
                            run_id,
                            RunState.STOPPED,
                            phase=step.step_id,
                            stop_reason=StopReason.CANCELLED,
                            outcome=RunOutcome.STOPPED,
                            expected_generation=gen,
                        )
                        self._mark_requests_completed(db_req_ids, generation=gen, outcome="stopped")
                        self._mark_requests_completed(
                            db_superseded_ids, generation=gen, outcome="superseded_by_stop"
                        )
                    else:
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

                step_cancel = threading.Event()
                stop_watcher = threading.Event()
                watched_action: list[str] = []
                db_path = self._ledger.db_path

                def check_before_launch() -> None:
                    # An accepted request may have arrived during lease setup.
                    action, _, _ = self._consume_pending_control_requests(run_id)
                    if action or any(e is not None and e.is_set() for e in (
                        stop_event, cancel_event, pause_event
                    )):
                        step_cancel.set()

                def _watch_signals() -> None:
                    poll_ledger: RunLedger | None = None
                    try:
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
                            try:
                                if poll_ledger is None:
                                    poll_ledger = RunLedger(db_path)
                                pending = poll_ledger.list_pending_control_requests(run_id)
                            except sqlite3.OperationalError:
                                # Retry transient SQLite lock/IO errors on next poll tick.
                                continue
                            if pending:
                                stop_ids = [r["request_id"] for r in pending if r["action"] == "stop"]
                                pause_ids = [r["request_id"] for r in pending if r["action"] == "pause"]
                                if stop_ids:
                                    watched_action.append("stop")
                                    step_cancel.set()
                                    break
                                if pause_ids:
                                    watched_action.append("pause")
                                    step_cancel.set()
                                    break
                    finally:
                        if poll_ledger is not None:
                            poll_ledger.close()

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
                            before_launch=check_before_launch,
                        )
                        gpu_seconds = lease.gpu_seconds
                    else:
                        check_before_launch()
                        res = self._runner.run(step.request, cancel_event=step_cancel)
                except BaseException as exc:
                    stop_watcher.set()
                    if watcher.is_alive():
                        watcher.join(timeout=2.0)
                    actual_gpu_secs, quarantined = self._lookup_attempt_lease(
                        project_id, run_id, attempt_id
                    )
                    gpu_seconds = max(gpu_seconds, actual_gpu_secs)
                    if quarantined:
                        status = "quarantined"
                    elif isinstance(exc, LeaseConflictError):
                        status = "busy"
                    else:
                        status = "failed"
                    try:
                        self._ledger.finish_attempt(
                            run_id,
                            attempt_id,
                            worker_generation=gen,
                            status=status,
                            exit_reason=type(exc).__name__,
                            gpu_seconds=gpu_seconds,
                        )
                        if quarantined:
                            self._ledger.transition_run(
                                run_id,
                                RunState.STOPPED,
                                phase=step.step_id,
                                stop_reason=StopReason.RISK_STOP,
                                outcome=RunOutcome.STOPPED,
                                expected_generation=gen,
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
                    # Read again after cleanup so a later stop takes priority.
                    action, applied, superseded = self._consume_pending_control_requests(run_id)
                    act = action or (watched_action[0] if watched_action else "cancel")
                    if any(e is not None and e.is_set() for e in (stop_event, cancel_event)):
                        act = "stop"
                    elif action is None and pause_event is not None and pause_event.is_set():
                        act = "pause"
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
                            applied if action == "stop" else [], generation=gen, outcome="stopped"
                        )
                        self._mark_requests_completed(
                            superseded if action == "stop" else applied,
                            generation=gen,
                            outcome="superseded_by_stop",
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
                            applied, generation=gen, outcome="paused"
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

                self._ledger.complete_step_attempt(
                    run_id,
                    step.step_id,
                    attempt_id,
                    worker_generation=gen,
                    gpu_seconds=gpu_seconds,
                    state={"stdout_tail": res.stdout_tail, "gpu_seconds": gpu_seconds},
                )
                sealed.add(step.step_id)

            # Arbitrate any pending control requests atomically with finalization.
            while True:
                db_action, db_req_ids, db_superseded_ids = self._consume_pending_control_requests(run_id)
                if db_action == "stop":
                    run = self._ledger.transition_run(
                        run_id,
                        RunState.STOPPED,
                        phase="stopped",
                        stop_reason=StopReason.CANCELLED,
                        outcome=RunOutcome.STOPPED,
                        expected_generation=gen,
                    )
                    self._mark_requests_completed(db_req_ids, generation=gen, outcome="stopped")
                    self._mark_requests_completed(
                        db_superseded_ids, generation=gen, outcome="superseded_by_stop"
                    )
                    return self._build_outcome(run)
                if db_action == "pause":
                    run = self._ledger.transition_run(
                        run_id, RunState.PAUSING, phase="finalizing", expected_generation=gen
                    )
                    run = self._ledger.transition_run(
                        run_id, RunState.PAUSED, phase="finalizing", expected_generation=gen
                    )
                    self._mark_requests_completed(db_req_ids, generation=gen, outcome="paused")
                    return self._build_outcome(run)
                try:
                    if run.state != RunState.FINALIZING:
                        run = self._ledger.transition_run(
                            run_id, RunState.FINALIZING, phase="finalizing", expected_generation=gen
                        )
                    run = self._ledger.transition_run(
                        run_id, RunState.SUCCEEDED, phase="done",
                        outcome=RunOutcome.BASELINE_ONLY, expected_generation=gen,
                    )
                    break
                except PendingControlRequestError:
                    continue
            return self._build_outcome(run)
        finally:
            self._ledger.release_executor(
                run_id, executor_id=executor_id, expected_generation=gen
            )

    def _build_outcome(self, run: RunRecord) -> WorkerOutcome:
        return WorkerOutcome(
            run=run,
            sealed_steps=sorted(self._ledger.get_sealed_step_ids(run.run_id)),
            total_gpu_seconds=self._ledger.total_gpu_seconds(run.run_id),
            detached_supported=False,
        )
