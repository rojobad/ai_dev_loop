"""Scheduler Codex review workflow for Phase 17.5."""

from __future__ import annotations

import json
import secrets
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Literal

from ai_dev_loop.iterations import correction_execution_envelope_path
from ai_dev_loop.review_result import CodexReviewResult, completion_status_for_review
from ai_dev_loop.runners.codex_failure import (
    FAILURE_CODE_CODEX_USAGE_LIMIT,
    CodexLimitEvidenceKind,
    is_codex_usage_limit_recovery_eligible,
    is_operational_review_block_kind,
)
from ai_dev_loop.scheduler.application.attempt_backend import TerminationClass
from ai_dev_loop.scheduler.application.codex_capacity_probe import (
    CodexAppServerCapacityProbe,
    CodexCapacityObservation,
    CodexCapacityProbePort,
    CodexCapacityStatus,
)
from ai_dev_loop.scheduler.application.codex_evidence import (
    CodexEvidenceError,
    integrity_reason_kind_from_codex_evidence,
    load_authenticated_codex_implementer_outcome,
    load_authenticated_codex_outcome,
    load_validated_review_result,
    validate_codex_review_outcome_integrity,
)
from ai_dev_loop.scheduler.application.codex_routing_auto_retry import (
    classify_codex_workspace_routing_timeout_from_outcome,
    routing_auto_retry_fields_for_new_failure,
)
from ai_dev_loop.scheduler.application.contracts import SchedulerEngineError, TickRunReceipt
from ai_dev_loop.scheduler.application.review_budget import effective_review_ceiling_for_run
from ai_dev_loop.scheduler.application.review_retry import ReviewRetryService
from ai_dev_loop.scheduler.application.sequence_handoff import SequenceHandoffService
from ai_dev_loop.scheduler.application.tick_fencing import tick_lease_is_active
from ai_dev_loop.scheduler.domain.codex_contract import (
    BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_ID,
    BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND,
    BOOTSTRAP_CODEX_REVIEW_EFFECT_ID,
    BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND,
    CODEX_IMPLEMENTER_RESERVATION_HOLD_BLOCK_KINDS,
    IMPLEMENTER_ATTEMPT_EFFECT_KINDS,
    RESUME_CODEX_IMPLEMENTER_EFFECT_ID,
    RESUME_CODEX_IMPLEMENTER_EFFECT_KIND,
    RESUME_CODEX_REVIEW_EFFECT_ID,
    RESUME_CODEX_REVIEW_EFFECT_KIND,
    SCHEDULER_CODEX_BINDING_ARTIFACT,
    SCHEDULER_CODEX_UNCERTAINTY_ARTIFACT,
    codex_implementer_session_rel,
    codex_implementer_wait_intent_rel,
)
from ai_dev_loop.scheduler.domain.codex_routing_policy import (
    FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT,
    ROUTING_AUTO_RETRY_DELAY_SECONDS,
)
from ai_dev_loop.scheduler.domain.common import encode_utc_instant
from ai_dev_loop.scheduler.domain.cursor_contract import (
    NORMALIZE_STAGING_EFFECT_ID,
    NORMALIZE_STAGING_EFFECT_KIND,
)
from ai_dev_loop.scheduler.domain.events import (
    CodexBootstrapUncertainEvent,
    CodexCapacityAvailableEvent,
    CodexImplementerBlockedEvent,
    CodexImplementerTurnCompletedEvent,
    CodexReviewBlockedEvent,
    CodexReviewerBoundEvent,
    CodexReviewRetryableFailureEvent,
    CodexReviewScheduledEvent,
    CodexUsageCapacityDetectedEvent,
    MaxIterationsReachedEvent,
    RunCompletedEvent,
    RunCompletedWithResidualRiskEvent,
    WaitingForCursorFixEnteredEvent,
)
from ai_dev_loop.scheduler.domain.reducer import (
    apply_codex_bootstrap_uncertain,
    apply_codex_capacity_available,
    apply_codex_implementer_blocked,
    apply_codex_implementer_turn_completed,
    apply_codex_review_blocked,
    apply_codex_review_retryable_failure,
    apply_codex_reviewer_bound,
    apply_codex_usage_capacity_detected,
    apply_implementer_usage_capacity_detected,
    apply_max_iterations_reached,
    apply_run_completed,
    apply_run_completed_with_residual_risk,
    apply_waiting_for_cursor_fix_entered,
)
from ai_dev_loop.scheduler.domain.state import (
    AwaitingCodexReviewState,
    BlockedState,
    CodexCapacityContinuation,
    PreflightCompleteState,
    WaitingCodexCapacityState,
    WaitingCodexReviewRetryState,
    WaitingForCursorFixState,
    resolved_implementer_provider,
)
from ai_dev_loop.scheduler.infrastructure.protected_artifacts import (
    ProtectedArtifactError,
    ProtectedArtifactStore,
)
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore
from ai_dev_loop.state import sha256_file, utc_now

_CAPACITY_UNAVAILABLE_DETAIL_MAX = 80


def _capacity_unavailable_detail(
    role: Literal["implementer", "reviewer"],
    observation: CodexCapacityObservation,
) -> str:
    reason = observation.reason.value if observation.reason is not None else "unknown"
    return f"role={role} reason={reason}"[:_CAPACITY_UNAVAILABLE_DETAIL_MAX]


class CodexWorkflowService:
    def __init__(
        self,
        store: SqliteSchedulerStore,
        artifacts: ProtectedArtifactStore,
        *,
        now_factory: Callable[[], datetime] | None = None,
        event_id_factory: Callable[[], str] | None = None,
        dispatch_id_factory: Callable[[], str] | None = None,
        capacity_probe: CodexCapacityProbePort | None = None,
        sequence_handoff: SequenceHandoffService | None = None,
    ) -> None:
        self.store = store
        self.artifacts = artifacts
        from ai_dev_loop.scheduler.application.usage_ingestion import bind_usage_artifacts

        bind_usage_artifacts(store, artifacts)
        self._now_factory = now_factory or (lambda: utc_now())
        self._event_id_factory = event_id_factory or (lambda: f"evt-{secrets.token_hex(16)}")
        self._dispatch_id_factory = dispatch_id_factory or (lambda: f"fx-{secrets.token_hex(16)}")
        self._capacity_probe = capacity_probe or CodexAppServerCapacityProbe()
        self._sequence_handoff = sequence_handoff

    def process_run(
        self,
        tick_owner_id: str,
        tick_lease_generation: int,
        run_id: str,
    ) -> list[TickRunReceipt]:
        receipts: list[TickRunReceipt] = []
        auto_retry = self._maybe_authorize_automatic_routing_retry(
            tick_owner_id,
            tick_lease_generation,
            run_id,
        )
        if auto_retry is not None:
            receipts.append(auto_retry)
        capacity = self._maybe_probe_codex_capacity(
            tick_owner_id,
            tick_lease_generation,
            run_id,
        )
        if capacity is not None:
            receipts.append(capacity)
        scheduled = self._maybe_schedule_codex_review_effect(
            tick_owner_id,
            tick_lease_generation,
            run_id,
        )
        if scheduled is not None:
            receipts.append(scheduled)
        implementer_ingested = self._maybe_ingest_completed_implementer_attempt(
            tick_owner_id,
            tick_lease_generation,
            run_id,
        )
        if implementer_ingested is not None:
            receipts.append(implementer_ingested)
        ingested = self._maybe_ingest_completed_codex_attempt(
            tick_owner_id,
            tick_lease_generation,
            run_id,
        )
        if ingested is not None:
            receipts.append(ingested)
        return receipts

    def _maybe_probe_codex_capacity(
        self,
        tick_owner_id: str,
        tick_lease_generation: int,
        run_id: str,
    ) -> TickRunReceipt | None:
        now = self._now_factory()
        with self.store.begin_read() as conn:
            if not tick_lease_is_active(
                self.store,
                conn,
                owner_id=tick_owner_id,
                generation=tick_lease_generation,
                now=now,
            ):
                return None
            if self.store.get_nonterminal_attempt_for_run(conn, run_id) is not None:
                return None
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, WaitingCodexCapacityState):
                return None
            review_iteration = state.codex.review_iteration
            continuation = state.codex.capacity_continuation
            capacity_role: Literal["implementer", "reviewer"] = (
                "implementer"
                if continuation is not None and continuation.role == "implementer"
                else "reviewer"
            )
            if capacity_role == "implementer":
                implementer = state.context.implementer
                if (
                    implementer is None
                    or implementer.provider != "codex"
                    or implementer.command is None
                ):
                    return TickRunReceipt(
                        run_id=run_id,
                        action="codex_capacity_state_changed",
                        detail="codex_implementer_capacity_binding_invalid",
                    )
                codex_command = implementer.command
            else:
                codex_command = state.context.codex.command

        observation = self._capacity_probe.probe(codex_command)
        if observation.status == CodexCapacityStatus.EXHAUSTED:
            return TickRunReceipt(run_id=run_id, action="codex_capacity_exhausted")
        if observation.status == CodexCapacityStatus.UNAVAILABLE:
            return TickRunReceipt(
                run_id=run_id,
                action="codex_capacity_probe_unavailable",
                detail=_capacity_unavailable_detail(capacity_role, observation),
            )

        event = CodexCapacityAvailableEvent(
            run_id=run_id,
            review_iteration=review_iteration,
            capacity_role=capacity_role,
        )
        with self.store.begin_immediate() as conn:
            commit_now = self._now_factory()
            now_text = commit_now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            if not tick_lease_is_active(
                self.store,
                conn,
                owner_id=tick_owner_id,
                generation=tick_lease_generation,
                now=commit_now,
            ):
                return None
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, WaitingCodexCapacityState):
                return TickRunReceipt(run_id=run_id, action="codex_capacity_state_changed")
            current_continuation = state.codex.capacity_continuation
            if capacity_role == "implementer" and (
                current_continuation is None or current_continuation.role != "implementer"
            ):
                return TickRunReceipt(run_id=run_id, action="codex_capacity_state_changed")
            new_state = apply_codex_capacity_available(state, event, now_text=now_text)
            if (
                current_continuation is not None
                and current_continuation.role == "implementer"
                and current_continuation.no_session_bootstrap
            ):
                assert new_state.codex is not None
                new_state = new_state.model_copy(
                    update={
                        "codex": new_state.codex.model_copy(
                            update={
                                "implementer_no_session_bootstrap_retries": (
                                    state.codex.implementer_no_session_bootstrap_retries + 1
                                )
                            }
                        )
                    }
                )
            event_id = self._event_id_factory()
            sequence = self.store.next_event_sequence(conn, run_id)
            self.store.append_event(
                conn,
                event_id=event_id,
                run_id=run_id,
                sequence=sequence,
                event=event,
                now=commit_now,
            )
            if not self.store.compare_and_swap_state(
                conn,
                run_id=run_id,
                expected_version=version,
                new_state=new_state,
                now=commit_now,
            ):
                return TickRunReceipt(run_id=run_id, action="codex_capacity_cas_lost")
            if current_continuation is not None and current_continuation.role == "implementer":
                if current_continuation.session_id:
                    effect_id = RESUME_CODEX_IMPLEMENTER_EFFECT_ID
                    effect_kind = RESUME_CODEX_IMPLEMENTER_EFFECT_KIND
                else:
                    effect_id = BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_ID
                    effect_kind = BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND
                self.store.insert_effect(
                    conn,
                    dispatch_id=self._dispatch_id_factory(),
                    source_event_id=event_id,
                    run_id=run_id,
                    effect_id=effect_id,
                    effect_kind=effect_kind,
                    effect_payload={
                        "iteration": new_state.cursor.iteration,
                        "turn": current_continuation.turn,
                        "prompt_path": current_continuation.prompt_artifact_path,
                        "capacity_wait_generation": state.codex.capacity_wait_generation,
                    },
                    available_at=commit_now,
                    claimed_run_version=new_state.version,
                    now=commit_now,
                )
        return TickRunReceipt(run_id=run_id, action="codex_capacity_available")

    def _maybe_schedule_codex_review_effect(
        self,
        tick_owner_id: str,
        tick_lease_generation: int,
        run_id: str,
    ) -> TickRunReceipt | None:
        now = self._now_factory()
        with self.store.begin_read() as conn:
            if not tick_lease_is_active(
                self.store,
                conn,
                owner_id=tick_owner_id,
                generation=tick_lease_generation,
                now=now,
            ):
                return None
            if self.store.get_nonterminal_attempt_for_run(conn, run_id) is not None:
                return None
            completed = self.store.get_latest_completed_codex_attempt(conn, run_id)
            if completed is not None and int(completed["ingested"]) == 0:
                return None
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return None
            effects = self.store.list_eligible_effects(conn, run_id=run_id, now=now)
            codex_effects = [
                row
                for row in effects
                if str(row["effect_kind"])
                in {BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND, RESUME_CODEX_REVIEW_EFFECT_KIND}
            ]
            if codex_effects:
                return None
            review_iteration = state.cursor.iteration
            if not state.codex.reviewer_session_id:
                existing = conn.execute(
                    """
                    SELECT 1 FROM scheduler_effects
                    WHERE run_id = ?
                      AND effect_kind = ?
                      AND json_extract(effect_payload, '$.review_iteration') = ?
                    LIMIT 1
                    """,
                    (
                        run_id,
                        BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND,
                        review_iteration,
                    ),
                ).fetchone()
                if existing is not None:
                    return None

        with self.store.begin_immediate() as conn:
            commit_now = self._now_factory()
            if not tick_lease_is_active(
                self.store,
                conn,
                owner_id=tick_owner_id,
                generation=tick_lease_generation,
                now=commit_now,
            ):
                return None
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return None
            review_iteration = state.cursor.iteration
            if state.codex.reviewer_session_id:
                effect_id = RESUME_CODEX_REVIEW_EFFECT_ID
                effect_kind = RESUME_CODEX_REVIEW_EFFECT_KIND
            else:
                effect_id = BOOTSTRAP_CODEX_REVIEW_EFFECT_ID
                effect_kind = BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND
            schedule_event_id = self._event_id_factory()
            sequence = self.store.next_event_sequence(conn, run_id)
            self.store.append_event(
                conn,
                event_id=schedule_event_id,
                run_id=run_id,
                sequence=sequence,
                event=CodexReviewScheduledEvent(
                    run_id=run_id,
                    review_iteration=review_iteration,
                    effect_kind=effect_kind,
                ),
                now=commit_now,
            )
            dispatch_id = self._dispatch_id_factory()
            self.store.insert_effect(
                conn,
                dispatch_id=dispatch_id,
                source_event_id=schedule_event_id,
                run_id=run_id,
                effect_id=effect_id,
                effect_kind=effect_kind,
                effect_payload={"review_iteration": review_iteration},
                available_at=commit_now,
                claimed_run_version=version,
                now=commit_now,
            )
        return TickRunReceipt(run_id=run_id, action="codex_review_scheduled", detail=effect_kind)

    def _maybe_ingest_completed_implementer_attempt(
        self,
        tick_owner_id: str,
        tick_lease_generation: int,
        run_id: str,
    ) -> TickRunReceipt | None:
        now = self._now_factory()
        with self.store.begin_read() as conn:
            if not tick_lease_is_active(
                self.store,
                conn,
                owner_id=tick_owner_id,
                generation=tick_lease_generation,
                now=now,
            ):
                return None
            attempt = self.store.get_latest_completed_codex_implementer_attempt(conn, run_id)
            if attempt is None or int(attempt["ingested"]) == 1:
                return None
        return self._ingest_codex_implementer(run_id, attempt)

    def _authenticated_implementer_outcome(
        self,
        run_id: str,
        attempt: object,
    ) -> dict[str, object]:
        attempt_id = str(attempt["attempt_id"])  # type: ignore[index]
        dispatch_id = str(attempt["dispatch_id"])  # type: ignore[index]
        with self.store.begin_read() as conn:
            dispatch = self.store.get_effect_by_dispatch_id(conn, dispatch_id)
        if dispatch is None:
            raise CodexEvidenceError("implementer dispatch is missing")
        effect_kind = str(dispatch["effect_kind"])
        if effect_kind not in IMPLEMENTER_ATTEMPT_EFFECT_KINDS:
            raise CodexEvidenceError("attempt is not a Codex implementer attempt")
        raw_exit = attempt["exit_code"]  # type: ignore[index]
        raw_termination = attempt["termination_class"]  # type: ignore[index]
        return load_authenticated_codex_implementer_outcome(
            self.artifacts.run_root(run_id),
            attempt_id=attempt_id,
            unit_identity=str(attempt["unit_identity"]),  # type: ignore[index]
            result_rel=str(attempt["result_artifact_path"]),  # type: ignore[index]
            stdout_rel=str(attempt["stdout_artifact_path"]),  # type: ignore[index]
            stderr_rel=str(attempt["stderr_artifact_path"]),  # type: ignore[index]
            observed_exit_code=int(raw_exit) if raw_exit is not None else None,
            observed_termination=(
                TerminationClass(str(raw_termination)) if raw_termination is not None else None
            ),
            expected_envelope_sha256=(
                str(attempt["completion_envelope_sha256"])  # type: ignore[index]
                if attempt["completion_envelope_sha256"]  # type: ignore[index]
                else None
            ),
            expected_dispatch_id=dispatch_id,
            expected_effect_kind=effect_kind,
        )

    def _persist_implementer_binding(
        self,
        run_id: str,
        state: PreflightCompleteState | WaitingForCursorFixState,
        *,
        attempt_id: str,
        session_id: str,
        outcome: dict[str, object],
    ) -> tuple[str, str]:
        implementer = state.context.implementer
        if implementer is None or implementer.provider != "codex" or implementer.command is None:
            raise CodexEvidenceError("frozen Codex implementer binding is missing")
        if state.codex is not None and state.codex.reviewer_session_id == session_id:
            raise CodexEvidenceError("implementer identity collides with reviewer B")
        capture_rel = str(outcome.get("session_capture_path", "")).strip()
        capture_sha = str(outcome.get("session_capture_sha256", "")).strip()
        if not capture_rel or not capture_sha:
            raise CodexEvidenceError("implementer session capture artifact is missing")
        capture_path = self.artifacts.run_root(run_id) / capture_rel
        if sha256_file(capture_path) != capture_sha:
            raise CodexEvidenceError("implementer session capture digest mismatch")
        try:
            capture = json.loads(capture_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CodexEvidenceError("implementer session capture is invalid") from exc
        if not isinstance(capture, dict):
            raise CodexEvidenceError("implementer session capture must be an object")
        if (
            capture.get("role") != "implementer"
            or capture.get("session_id") != session_id
            or capture.get("attempt_id") != attempt_id
        ):
            raise CodexEvidenceError("implementer session capture binding mismatch")

        relative = codex_implementer_session_rel()
        path = self.artifacts.run_root(run_id) / relative
        if path.is_file():
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                raise CodexEvidenceError("implementer binding artifact is invalid") from exc
            if not isinstance(payload, dict):
                raise CodexEvidenceError("implementer binding artifact must be an object")
            if (
                payload.get("role") != "implementer"
                or payload.get("purpose") != "implementation"
                or payload.get("session_id") != session_id
                or payload.get("model") != implementer.model
                or payload.get("reasoning_effort") != implementer.reasoning_effort
            ):
                raise CodexEvidenceError("implementer binding artifact conflicts with identity")
            return relative, sha256_file(path)

        payload = {
            "schema_version": 1,
            "role": "implementer",
            "purpose": "implementation",
            "session_id": session_id,
            "model": implementer.model,
            "reasoning_effort": implementer.reasoning_effort,
            "bootstrap_attempt_id": attempt_id,
            "bound_at": self._now_factory().astimezone(UTC).isoformat(),
        }
        stored = self.artifacts.write_text_or_verify(
            run_id,
            relative,
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            max_bytes=16_384,
        )
        return stored.relative_path, stored.sha256

    def _load_implementer_wait_continuation(
        self,
        run_id: str,
        *,
        attempt_id: str,
        outcome: dict[str, object],
        session_id: str | None,
        no_session_bootstrap: bool,
    ) -> CodexCapacityContinuation:
        relative = codex_implementer_wait_intent_rel(attempt_id)
        recorded_relative = str(outcome.get("wait_intent_path", "")).strip()
        recorded_sha = str(outcome.get("wait_intent_sha256", "")).strip()
        if recorded_relative != relative or not recorded_sha:
            raise CodexEvidenceError("implementer capacity wait intent reference mismatch")
        path = self.artifacts.run_root(run_id) / relative
        if sha256_file(path) != recorded_sha:
            raise CodexEvidenceError("implementer capacity wait intent digest mismatch")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CodexEvidenceError("implementer capacity wait intent is invalid") from exc
        if not isinstance(payload, dict):
            raise CodexEvidenceError("implementer capacity wait intent must be an object")
        expected = {
            "role": "implementer",
            "turn": str(outcome.get("turn", "")),
            "prompt_sha256": str(outcome.get("prompt_sha256", "")),
            "prompt_artifact_path": str(outcome.get("prompt_artifact_path", "")),
            "terminated_attempt_id": attempt_id,
        }
        if any(payload.get(key) != value for key, value in expected.items()):
            raise CodexEvidenceError("implementer capacity wait intent binding mismatch")
        recorded_session = str(payload.get("session_id") or "").strip() or None
        if recorded_session != session_id:
            raise CodexEvidenceError("implementer capacity wait session mismatch")
        capture_path = str(payload.get("session_capture_path") or "").strip()
        capture_sha = str(payload.get("session_capture_sha256") or "").strip()
        if capture_path != str(outcome.get("session_capture_path") or "").strip():
            raise CodexEvidenceError("implementer wait identity reference mismatch")
        if capture_sha != str(outcome.get("session_capture_sha256") or "").strip():
            raise CodexEvidenceError("implementer wait identity digest mismatch")
        partial_output_path = str(payload.get("partial_output_path") or "").strip() or None
        partial_output_sha = str(payload.get("partial_output_sha256") or "").strip() or None
        if partial_output_sha != str(outcome.get("final_sha256") or "").strip():
            raise CodexEvidenceError("implementer partial output digest binding mismatch")
        if partial_output_path is not None:
            partial = self.artifacts.run_root(run_id) / partial_output_path
            if not partial.is_file():
                raise CodexEvidenceError("implementer partial output artifact is missing")
            if partial_output_sha is None or sha256_file(partial) != partial_output_sha:
                raise CodexEvidenceError("implementer partial output digest mismatch")
        return CodexCapacityContinuation(
            role="implementer",
            turn=expected["turn"],  # type: ignore[arg-type]
            prompt_sha256=expected["prompt_sha256"],
            prompt_artifact_path=expected["prompt_artifact_path"],
            session_id=session_id,
            wait_intent_path=relative,
            wait_intent_sha256=recorded_sha,
            partial_output_path=partial_output_path,
            partial_output_sha256=partial_output_sha,
            terminated_attempt_id=attempt_id,
            no_session_bootstrap=no_session_bootstrap,
        )

    def _ingest_codex_implementer(self, run_id: str, attempt: object) -> TickRunReceipt:
        attempt_id = str(attempt["attempt_id"])  # type: ignore[index]
        try:
            outcome = self._authenticated_implementer_outcome(run_id, attempt)
        except (CodexEvidenceError, ValueError, TypeError, KeyError, OSError):
            return self._block_implementer(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_implementer_outcome_evidence_invalid",
                summary="authenticated Codex implementer outcome failed validation",
            )

        with self.store.begin_read() as conn:
            state, _, _ = self.store.load_validated_snapshot(conn, run_id)
        if not isinstance(state, (PreflightCompleteState, WaitingForCursorFixState)):
            return TickRunReceipt(run_id=run_id, action="implementer_ingest_state_changed")
        implementer = state.context.implementer
        if implementer is None or implementer.provider != "codex" or implementer.command is None:
            return self._block_implementer(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_implementer_binding_invalid",
                summary="run does not have frozen Codex implementer settings",
            )
        implementer_command = implementer.command
        effect_kind = str(outcome.get("effect_kind", ""))
        turn = str(outcome.get("turn", ""))
        expected_turn = "correction" if isinstance(state, WaitingForCursorFixState) else "initial"
        if turn != expected_turn:
            return self._block_implementer(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_implementer_turn_mismatch",
                summary="Codex implementer outcome does not match the pending turn",
            )
        checkpoint = state.codex
        bound_session = checkpoint.implementer_session_id if checkpoint is not None else None
        captured_session = str(outcome.get("session_id", "")).strip() or None
        uncertainty = str(outcome.get("bootstrap_uncertainty_reason", "")).strip()
        timed_out = bool(outcome.get("timed_out"))
        incomplete = bool(outcome.get("output_incomplete"))
        usage_limit = bool(outcome.get("usage_limit"))
        returncode = outcome.get("returncode", 0)
        if isinstance(returncode, bool) or not isinstance(returncode, int):
            returncode = 1

        if incomplete:
            return self._block_implementer(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_implementer_output_incomplete",
                summary="Codex implementer output was truncated; identity and termination are unsafe",
            )

        no_session_bootstrap = False
        if effect_kind == BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND:
            no_session_bootstrap = bool(
                usage_limit
                and captured_session is None
                and uncertainty == "missing_identity"
                and outcome.get("worktree_unchanged") is True
                and outcome.get("work_observed") is False
            )
            if captured_session is None and not no_session_bootstrap:
                return self._block_implementer(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_implementer_identity_uncertain",
                    summary="Codex implementer bootstrap identity is missing or conflicting",
                )
            if captured_session is not None and uncertainty:
                return self._block_implementer(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_implementer_identity_uncertain",
                    summary="Codex implementer bootstrap emitted uncertain identity evidence",
                )
        elif effect_kind == RESUME_CODEX_IMPLEMENTER_EFFECT_KIND:
            if not bound_session or captured_session != bound_session or uncertainty:
                return self._block_implementer(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_implementer_identity_conflict",
                    summary="Codex implementer resume did not preserve its exact identity",
                )
        else:
            return self._block_implementer(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_implementer_effect_invalid",
                summary="Codex implementer effect kind is not supported",
            )

        binding_path: str | None = None
        binding_sha: str | None = None
        effective_session = captured_session or bound_session
        if effective_session is not None:
            try:
                binding_path, binding_sha = self._persist_implementer_binding(
                    run_id,
                    state,
                    attempt_id=attempt_id,
                    session_id=effective_session,
                    outcome=outcome,
                )
            except (CodexEvidenceError, ProtectedArtifactError, OSError):
                return self._block_implementer(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_implementer_binding_conflict",
                    summary="Codex implementer identity artifact failed authentication",
                )

        if timed_out:
            if effective_session is None or binding_path is None or binding_sha is None:
                return self._block_implementer(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_implementer_timeout_evidence_invalid",
                    summary="Codex implementer timeout lacks a safely bound identity",
                )
            from ai_dev_loop.scheduler.application.implementer_timeout_retry import (
                CodexImplementerTimeoutEvidenceError,
                CodexImplementerTimeoutRetryService,
            )

            try:
                return CodexImplementerTimeoutRetryService(
                    self.store,
                    self.artifacts,
                    now_factory=self._now_factory,
                    event_id_factory=self._event_id_factory,
                    dispatch_id_factory=self._dispatch_id_factory,
                ).record_timeout(
                    run_id,
                    attempt_id,
                    binding_artifact_path=binding_path,
                    binding_artifact_sha256=binding_sha,
                )
            except CodexImplementerTimeoutEvidenceError:
                return self._block_implementer(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_implementer_timeout_evidence_invalid",
                    summary="Codex implementer timeout evidence failed authentication",
                )

        evidence_source = self._capacity_evidence_source_from_outcome(outcome)
        inferred_failure_kind = None
        if (
            not usage_limit
            and returncode > 0
            and str(attempt["termination_class"]) == TerminationClass.NONZERO_EXIT.value  # type: ignore[index]
            and effective_session is not None
        ):
            observation = self._capacity_probe.probe(implementer_command)
            if observation.status == CodexCapacityStatus.EXHAUSTED:
                # The adapter persisted the exact continuation before publishing
                # completion. Only this contemporaneous exhausted observation
                # gives an otherwise classified failure capacity-retry authority.
                usage_limit = True
                evidence_source = "post_failure_capacity_probe"
                inferred_failure_kind = "codex_implementer_failure"
            else:
                return self._block_implementer(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_implementer_failure",
                    summary=(
                        "Codex implementer exited unsuccessfully; "
                        f"post-failure capacity probe was {observation.status.value}"
                    ),
                    implementer_session_id=effective_session,
                    binding_artifact_path=binding_path,
                    binding_artifact_sha256=binding_sha,
                )

        if usage_limit:
            if (
                no_session_bootstrap
                and checkpoint is not None
                and checkpoint.implementer_no_session_bootstrap_retries >= 1
            ):
                return self._block_implementer(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_implementer_bootstrap_retry_exhausted",
                    summary="Codex implementer exhausted the single proven no-session bootstrap retry",
                )
            try:
                continuation = self._load_implementer_wait_continuation(
                    run_id,
                    attempt_id=attempt_id,
                    outcome=outcome,
                    session_id=effective_session,
                    no_session_bootstrap=no_session_bootstrap,
                )
            except (CodexEvidenceError, ValueError, OSError):
                return self._block_implementer(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_implementer_capacity_evidence_invalid",
                    summary="Codex implementer capacity continuation evidence is invalid",
                )
            event = CodexUsageCapacityDetectedEvent(
                run_id=run_id,
                review_iteration=state.cursor.iteration,
                evidence_source=evidence_source,
                operational_failure_kind=inferred_failure_kind,
                capacity_role="implementer",
                capacity_turn=expected_turn,  # type: ignore[arg-type]
            )
            now = self._now_factory()
            now_text = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            with self.store.begin_immediate() as conn:
                current, version, _ = self.store.load_validated_snapshot(conn, run_id)
                current_attempt = self.store.get_attempt_by_id(conn, attempt_id)
                if current_attempt is not None and int(current_attempt["ingested"]):
                    return TickRunReceipt(run_id=run_id, action="implementer_result_stale")
                if not isinstance(current, (PreflightCompleteState, WaitingForCursorFixState)):
                    return TickRunReceipt(run_id=run_id, action="implementer_ingest_state_changed")
                wait_state = apply_implementer_usage_capacity_detected(
                    current,
                    event,
                    now_text=now_text,
                    continuation=continuation,
                    implementer_session_id=effective_session,
                    binding_artifact_path=binding_path,
                    binding_artifact_sha256=binding_sha,
                )
                event_id = self._event_id_factory()
                sequence = self.store.next_event_sequence(conn, run_id)
                self.store.append_event(
                    conn,
                    event_id=event_id,
                    run_id=run_id,
                    sequence=sequence,
                    event=event,
                    now=now,
                )
                if not self.store.compare_and_swap_state(
                    conn,
                    run_id=run_id,
                    expected_version=version,
                    new_state=wait_state,
                    now=now,
                ):
                    return TickRunReceipt(run_id=run_id, action="implementer_capacity_cas_lost")
                self.store.mark_attempt_ingested(conn, attempt_id=attempt_id, now=now)
            return TickRunReceipt(run_id=run_id, action="waiting_codex_capacity")

        if returncode != 0:
            return self._block_implementer(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_implementer_failure",
                summary="Codex implementer exited with an unclassified failure",
                implementer_session_id=effective_session,
                binding_artifact_path=binding_path,
                binding_artifact_sha256=binding_sha,
            )
        if effective_session is None or binding_path is None or binding_sha is None:
            return self._block_implementer(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_implementer_identity_uncertain",
                summary="successful Codex implementation did not authenticate its identity",
            )

        now = self._now_factory()
        completion_event = CodexImplementerTurnCompletedEvent(
            run_id=run_id,
            iteration=state.cursor.iteration,
            turn=expected_turn,  # type: ignore[arg-type]
            implementer_session_id_prefix=effective_session[:8],
            binding_artifact_path=binding_path,
            binding_artifact_sha256=binding_sha,
        )
        with self.store.begin_immediate() as conn:
            current, version, _ = self.store.load_validated_snapshot(conn, run_id)
            current_attempt = self.store.get_attempt_by_id(conn, attempt_id)
            if current_attempt is not None and int(current_attempt["ingested"]):
                return TickRunReceipt(run_id=run_id, action="implementer_result_stale")
            if not isinstance(current, (PreflightCompleteState, WaitingForCursorFixState)):
                return TickRunReceipt(run_id=run_id, action="implementer_ingest_state_changed")
            ready = apply_codex_implementer_turn_completed(
                current,
                completion_event,
                now_text=now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                implementer_session_id=effective_session,
            )
            event_id = self._event_id_factory()
            sequence = self.store.next_event_sequence(conn, run_id)
            self.store.append_event(
                conn,
                event_id=event_id,
                run_id=run_id,
                sequence=sequence,
                event=completion_event,
                now=now,
            )
            if not self.store.compare_and_swap_state(
                conn,
                run_id=run_id,
                expected_version=version,
                new_state=ready,
                now=now,
            ):
                return TickRunReceipt(run_id=run_id, action="implementer_ingest_cas_lost")
            self.store.mark_attempt_ingested(conn, attempt_id=attempt_id, now=now)
            self.store.insert_effect(
                conn,
                dispatch_id=self._dispatch_id_factory(),
                source_event_id=event_id,
                run_id=run_id,
                effect_id=NORMALIZE_STAGING_EFFECT_ID,
                effect_kind=NORMALIZE_STAGING_EFFECT_KIND,
                effect_payload={"iteration": ready.cursor.iteration},
                available_at=now,
                claimed_run_version=ready.version,
                now=now,
            )
        return TickRunReceipt(run_id=run_id, action="codex_implementer_turn_completed")

    def _maybe_ingest_completed_codex_attempt(
        self,
        tick_owner_id: str,
        tick_lease_generation: int,
        run_id: str,
    ) -> TickRunReceipt | None:
        now = self._now_factory()
        with self.store.begin_read() as conn:
            if not tick_lease_is_active(
                self.store,
                conn,
                owner_id=tick_owner_id,
                generation=tick_lease_generation,
                now=now,
            ):
                return None
            attempt = self.store.get_latest_completed_codex_attempt(conn, run_id)
            if attempt is None:
                return None
            if int(attempt["ingested"]) == 1:
                return None
        return self._ingest_codex_review(run_id, attempt)

    def _authenticated_outcome(self, run_id: str, attempt: object) -> dict[str, object]:
        attempt_id = str(attempt["attempt_id"])  # type: ignore[index]
        unit_identity = str(attempt["unit_identity"])  # type: ignore[index]
        result_rel = str(attempt["result_artifact_path"])  # type: ignore[index]
        stdout_rel = str(attempt["stdout_artifact_path"])  # type: ignore[index]
        stderr_rel = str(attempt["stderr_artifact_path"])  # type: ignore[index]
        exit_code = attempt["exit_code"]  # type: ignore[index]
        observed_exit = int(exit_code) if exit_code is not None else None
        dispatch_id = str(attempt["dispatch_id"])  # type: ignore[index]
        envelope_sha = attempt["completion_envelope_sha256"]  # type: ignore[index]
        with self.store.begin_read() as conn:
            dispatch = self.store.get_effect_by_dispatch_id(conn, dispatch_id)
        expected_effect_kind = str(dispatch["effect_kind"]) if dispatch is not None else None
        return load_authenticated_codex_outcome(
            self.artifacts.run_root(run_id),
            attempt_id=attempt_id,
            unit_identity=unit_identity,
            result_rel=result_rel,
            stdout_rel=stdout_rel,
            stderr_rel=stderr_rel,
            observed_exit_code=observed_exit,
            expected_envelope_sha256=str(envelope_sha) if envelope_sha else None,
            expected_dispatch_id=dispatch_id,
            expected_effect_kind=expected_effect_kind,
        )

    def _ingest_codex_review(self, run_id: str, attempt: object) -> TickRunReceipt:
        attempt_id = str(attempt["attempt_id"])  # type: ignore[index]
        run_root = self.artifacts.run_root(run_id)
        try:
            outcome = self._authenticated_outcome(run_id, attempt)
        except (CodexEvidenceError, ValueError, TypeError, KeyError, OSError):
            return self._block_review(
                run_id,
                attempt_id=attempt_id,
                reason_kind="outcome_evidence_invalid",
                summary="authenticated codex outcome failed validation",
            )

        uncertainty = str(outcome.get("bootstrap_uncertainty_reason", "")).strip()
        if uncertainty:
            return self._handle_bootstrap_uncertainty(
                run_id,
                attempt_id=attempt_id,
                uncertainty_reason=uncertainty,
                outcome=outcome,
            )

        if is_codex_usage_limit_recovery_eligible(outcome):
            with self.store.begin_read() as conn:
                state, _, _ = self.store.load_validated_snapshot(conn, run_id)
            if isinstance(state, AwaitingCodexReviewState):
                evidence_kind = str(outcome.get("limit_evidence_kind", "")).strip()
                if evidence_kind == CodexLimitEvidenceKind.STRUCTURED_USAGE_LIMIT.value:
                    return self._handle_codex_usage_capacity(
                        run_id,
                        attempt_id=attempt_id,
                        outcome=outcome,
                    )
                if (
                    evidence_kind == CodexLimitEvidenceKind.PROVIDER_MESSAGE_LIMIT.value
                    and self._has_provider_message_repeat_lineage(state)
                ):
                    return self._probe_then_route_review_failure(
                        run_id,
                        attempt_id=attempt_id,
                        review_iteration=state.cursor.iteration,
                        failure_kind=FAILURE_CODE_CODEX_USAGE_LIMIT,
                        outcome=outcome,
                    )
            return self._handle_codex_usage_capacity(
                run_id,
                attempt_id=attempt_id,
                outcome=outcome,
            )

        if str(outcome.get("failure_code", "")).strip() == FAILURE_CODE_CODEX_USAGE_LIMIT:
            if outcome.get("timed_out"):
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_review_timeout",
                    summary="codex review timed out before producing a valid schema result",
                )
            review_block_reason = str(outcome.get("review_block_reason", "")).strip()
            if review_block_reason:
                summary = (
                    "codex review output truncated before a valid schema result"
                    if review_block_reason == "codex_review_output_truncated"
                    else "codex review blocked before producing a valid schema result"
                )
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind=review_block_reason,
                    summary=summary,
                )

        dispatch_id = str(attempt["dispatch_id"])  # type: ignore[index]
        with self.store.begin_read() as conn:
            state, _, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_ingest_state_changed")
            bound_session = state.codex.reviewer_session_id
            dispatch = self.store.get_effect_by_dispatch_id(conn, dispatch_id)
            if dispatch is None:
                return TickRunReceipt(run_id=run_id, action="codex_ingest_dispatch_missing")
            payload = dispatch["effect_payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            if not isinstance(payload, dict):
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_dispatch_payload_invalid",
                    summary="codex effect payload is not a JSON object",
                )
            review_iteration = int(payload.get("review_iteration", state.cursor.iteration))
            effect_kind = str(outcome.get("effect_kind", ""))

        output_truncated = bool(outcome.get("stdout_truncated") or outcome.get("stderr_truncated"))
        bootstrap_session_id = str(outcome.get("bootstrap_session_id", "")).strip()
        if effect_kind == BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND and bootstrap_session_id:
            with self.store.begin_read() as conn:
                state, _, _ = self.store.load_validated_snapshot(conn, run_id)
                if not isinstance(state, AwaitingCodexReviewState):
                    return TickRunReceipt(run_id=run_id, action="codex_ingest_state_changed")
            bound = self._persist_reviewer_binding(
                run_id,
                state,
                bootstrap_session_id=bootstrap_session_id,
                outcome=outcome,
            )
            if isinstance(bound, TickRunReceipt):
                return bound
            bound_session = bound

        try:
            validate_codex_review_outcome_integrity(
                outcome,
                run_root=run_root,
                expected_review_iteration=review_iteration,
                expected_effect_kind=effect_kind,
                bound_session_id=bound_session,
            )
        except CodexEvidenceError as exc:
            return self._block_review(
                run_id,
                attempt_id=attempt_id,
                reason_kind=integrity_reason_kind_from_codex_evidence(exc),
                summary=str(exc)[:240],
            )

        operational = self._operational_failure_from_outcome(outcome, attempt=attempt)
        if operational is not None:
            reason_kind, summary = operational
            if reason_kind == "codex_routing_evidence_invalid":
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind=reason_kind,
                    summary=summary,
                )
            if is_operational_review_block_kind(reason_kind):
                return self._handle_operational_review_failure(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind=reason_kind,
                    summary=summary,
                    outcome=outcome,
                )

        result_path = str(outcome.get("review_result_path", "")).strip()
        result_sha = str(outcome.get("review_result_sha256", "")).strip()
        if not result_path or not result_sha:
            return self._handle_operational_review_failure(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_review_outcome_invalid",
                summary="codex outcome missing review result binding",
                outcome=outcome,
            )
        if outcome.get("timed_out"):
            return self._handle_operational_review_failure(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_review_timeout",
                summary="codex review timed out before producing a valid schema result",
                outcome=outcome,
            )
        returncode = outcome.get("returncode", 0)
        if isinstance(returncode, bool) or not isinstance(returncode, int) or returncode != 0:
            return self._handle_operational_review_failure(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_review_outcome_invalid",
                summary="codex review exited before producing a valid schema result",
                outcome=outcome,
            )

        try:
            review = load_validated_review_result(run_root, outcome)
        except CodexEvidenceError as exc:
            if output_truncated:
                return self._handle_operational_review_failure(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_review_output_truncated",
                    summary="codex review output truncated before a valid schema result",
                    outcome=outcome,
                )
            return self._handle_operational_review_failure(
                run_id,
                attempt_id=attempt_id,
                reason_kind="codex_review_outcome_invalid",
                summary=str(exc)[:240],
                outcome=outcome,
            )

        return self._apply_review_decision(
            run_id,
            attempt_id=attempt_id,
            review_iteration=review_iteration,
            review=review,
            outcome=outcome,
        )

    def _persist_reviewer_binding(
        self,
        run_id: str,
        state: AwaitingCodexReviewState,
        *,
        bootstrap_session_id: str,
        outcome: dict[str, object],
    ) -> TickRunReceipt | str:
        if state.codex.implementer_session_id == bootstrap_session_id:
            return self._block_review(
                run_id,
                attempt_id=str(outcome.get("attempt_id", "")),
                reason_kind="agent_identity_collision",
                summary="reviewer B identity conflicts with the bound implementer",
            )
        if state.codex.reviewer_session_id:
            if state.codex.reviewer_session_id != bootstrap_session_id:
                return self._block_review(
                    run_id,
                    attempt_id=str(outcome.get("attempt_id", "")),
                    reason_kind="reviewer_identity_conflict",
                    summary="late bootstrap identity conflicts with bound reviewer",
                )
            return state.codex.reviewer_session_id
        events_rel = str(outcome.get("events_path", ""))
        events_sha = sha256_file(self.artifacts.run_root(run_id) / events_rel) if events_rel else ""
        now_text = self._now_factory().astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        bound_at = now_text
        binding_path = self.artifacts.run_root(run_id) / SCHEDULER_CODEX_BINDING_ARTIFACT
        if binding_path.is_file():
            try:
                existing = json.loads(binding_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                existing = None
            if isinstance(existing, dict):
                existing_prefix = str(existing.get("bootstrap_session_id_prefix", ""))
                existing_events_sha = str(existing.get("bootstrap_events_sha256", ""))
                if existing_prefix and existing_prefix != bootstrap_session_id[:8]:
                    return self._block_review(
                        run_id,
                        attempt_id=str(outcome.get("attempt_id", "")),
                        reason_kind="reviewer_binding_artifact_conflict",
                        summary="reviewer binding artifact conflicts with bootstrap identity",
                    )
                if existing_events_sha and events_sha and existing_events_sha != events_sha:
                    return self._block_review(
                        run_id,
                        attempt_id=str(outcome.get("attempt_id", "")),
                        reason_kind="reviewer_binding_artifact_conflict",
                        summary="reviewer binding artifact conflicts with bootstrap events",
                    )
                if existing_events_sha == events_sha:
                    bound_at = str(existing.get("bootstrap_bound_at", "") or now_text)
        binding_payload = {
            "review_model": state.context.codex.review_model,
            "review_reasoning_effort": state.context.codex.review_reasoning_effort,
            "bootstrap_session_id_prefix": bootstrap_session_id[:8],
            "bootstrap_events_sha256": events_sha,
            "bootstrap_bound_at": bound_at,
        }
        try:
            stored = self.artifacts.write_text_or_verify(
                run_id,
                SCHEDULER_CODEX_BINDING_ARTIFACT,
                json.dumps(binding_payload, indent=2, sort_keys=True) + "\n",
                max_bytes=16_384,
            )
        except ProtectedArtifactError as exc:
            return self._block_review(
                run_id,
                attempt_id=str(outcome.get("attempt_id", "")),
                reason_kind="reviewer_binding_artifact_conflict",
                summary=str(exc)[:240],
            )
        with self.store.begin_immediate() as conn:
            current_state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(current_state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_bind_state_changed")
            if current_state.codex.reviewer_session_id:
                if current_state.codex.reviewer_session_id != bootstrap_session_id:
                    return self._block_review(
                        run_id,
                        attempt_id=str(outcome.get("attempt_id", "")),
                        reason_kind="reviewer_identity_conflict",
                        summary="concurrent bootstrap identity conflict",
                    )
                return current_state.codex.reviewer_session_id
            event = CodexReviewerBoundEvent(
                run_id=run_id,
                reviewer_session_id_prefix=bootstrap_session_id[:8],
                binding_artifact_path=stored.relative_path,
                binding_artifact_sha256=stored.sha256,
            )
            new_state = apply_codex_reviewer_bound(
                current_state,
                event,
                now_text=now_text,
                reviewer_session_id=bootstrap_session_id,
            )
            event_id = self._event_id_factory()
            sequence = self.store.next_event_sequence(conn, run_id)
            self.store.append_event(
                conn,
                event_id=event_id,
                run_id=run_id,
                sequence=sequence,
                event=event,
                now=self._now_factory(),
            )
            if not self.store.compare_and_swap_state(
                conn,
                run_id=run_id,
                expected_version=version,
                new_state=new_state,
                now=self._now_factory(),
            ):
                return TickRunReceipt(run_id=run_id, action="codex_bind_cas_lost")
        return bootstrap_session_id

    def _handle_codex_usage_capacity(
        self,
        run_id: str,
        *,
        attempt_id: str,
        outcome: dict[str, object],
    ) -> TickRunReceipt:
        dispatch_id = str(outcome.get("dispatch_id", ""))
        with self.store.begin_read() as conn:
            state, _, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_usage_state_changed")
            dispatch = self.store.get_effect_by_dispatch_id(conn, dispatch_id)
            if dispatch is None:
                return TickRunReceipt(run_id=run_id, action="codex_usage_dispatch_missing")
            payload = dispatch["effect_payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            if not isinstance(payload, dict):
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_dispatch_payload_invalid",
                    summary="codex effect payload is not a JSON object",
                )
            review_iteration = int(payload.get("review_iteration", state.cursor.iteration))
            effect_kind = str(outcome.get("effect_kind", ""))

        bound_session = state.codex.reviewer_session_id
        bootstrap_session_id = str(outcome.get("bootstrap_session_id", "")).strip()
        if (
            effect_kind == BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND
            and bootstrap_session_id
            and not bound_session
        ):
            bound = self._persist_reviewer_binding(
                run_id,
                state,
                bootstrap_session_id=bootstrap_session_id,
                outcome=outcome,
            )
            if isinstance(bound, TickRunReceipt):
                return bound
            bound_session = bound
        if not bound_session:
            uncertainty = str(outcome.get("bootstrap_uncertainty_reason", "")).strip()
            if uncertainty:
                return self._handle_bootstrap_uncertainty(
                    run_id,
                    attempt_id=attempt_id,
                    uncertainty_reason=uncertainty,
                    outcome=outcome,
                )
            return self._handle_bootstrap_uncertainty(
                run_id,
                attempt_id=attempt_id,
                uncertainty_reason="missing_identity",
                outcome=outcome,
            )

        now = self._now_factory()
        now_text = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        evidence_source = self._capacity_evidence_source_from_outcome(outcome)
        event = CodexUsageCapacityDetectedEvent(
            run_id=run_id,
            review_iteration=review_iteration,
            evidence_source=evidence_source,
        )
        with self.store.begin_immediate() as conn:
            current_state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(current_state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_usage_state_changed")
            if not current_state.codex.reviewer_session_id:
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_bootstrap_uncertain",
                    summary="Codex usage limit before reviewer B was durably bound",
                )
            new_state = apply_codex_usage_capacity_detected(
                current_state,
                event,
                now_text=now_text,
            )
            event_id = self._event_id_factory()
            sequence = self.store.next_event_sequence(conn, run_id)
            self.store.append_event(
                conn,
                event_id=event_id,
                run_id=run_id,
                sequence=sequence,
                event=event,
                now=now,
            )
            if not self.store.compare_and_swap_state(
                conn,
                run_id=run_id,
                expected_version=version,
                new_state=new_state,
                now=now,
            ):
                return TickRunReceipt(run_id=run_id, action="codex_usage_cas_lost")
            self.store.mark_attempt_ingested(conn, attempt_id=attempt_id, now=now)
        return TickRunReceipt(run_id=run_id, action="waiting_codex_capacity")

    def _handle_bootstrap_uncertainty(
        self,
        run_id: str,
        *,
        attempt_id: str,
        uncertainty_reason: str,
        outcome: dict[str, object],
    ) -> TickRunReceipt:
        now = self._now_factory()
        artifact = {
            "reason": uncertainty_reason,
            "events_path": outcome.get("events_path"),
            "recorded_at": now.astimezone(UTC).isoformat(),
        }
        self.artifacts.write_text(
            run_id,
            SCHEDULER_CODEX_UNCERTAINTY_ARTIFACT,
            json.dumps(artifact, indent=2, sort_keys=True) + "\n",
            max_bytes=16_384,
        )
        with self.store.begin_immediate() as conn:
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_uncertain_state_changed")
            event = CodexBootstrapUncertainEvent(
                run_id=run_id,
                uncertainty_reason=uncertainty_reason,
            )
            now_text = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            new_state = apply_codex_bootstrap_uncertain(state, event, now_text=now_text)
            self._append_block(
                conn, run_id=run_id, event=event, new_state=new_state, version=version, now=now
            )
            self.store.mark_attempt_ingested(conn, attempt_id=attempt_id, now=now)
        return TickRunReceipt(run_id=run_id, action="blocked", detail="codex_bootstrap_uncertain")

    def _apply_review_decision(
        self,
        run_id: str,
        *,
        attempt_id: str,
        review_iteration: int,
        review: CodexReviewResult,
        outcome: dict[str, object],
    ) -> TickRunReceipt:
        now = self._now_factory()
        now_text = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        result_path = str(outcome["review_result_path"])
        result_sha = str(outcome["review_result_sha256"])
        completion = completion_status_for_review(review)

        with self.store.begin_read() as conn:
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_decision_state_changed")
            max_reviews = effective_review_ceiling_for_run(
                self.store,
                conn,
                state,
                artifacts=self.artifacts,
            )

        if review.has_actionable_findings and review_iteration >= max_reviews:
            fix_path = str(outcome.get("fix_prompt_path", "")).strip()
            fix_sha = str(outcome.get("fix_prompt_sha256", "")).strip()
            envelope_path = str(outcome.get("execution_envelope_path", "")).strip()
            envelope_sha = str(outcome.get("execution_envelope_sha256", "")).strip()
            if not fix_path or not fix_sha:
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="fix_prompt_missing",
                    summary="exhausted review requires persisted fix prompt",
                )
            if not envelope_path or not envelope_sha:
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="fix_prompt_missing",
                    summary="exhausted review requires persisted correction envelope",
                )
            max_event = MaxIterationsReachedEvent(
                run_id=run_id,
                review_iteration=review_iteration,
                review_result_path=result_path,
                review_result_sha256=result_sha,
                fix_prompt_path=fix_path,
                fix_prompt_sha256=fix_sha,
                correction_envelope_path=envelope_path,
                correction_envelope_sha256=envelope_sha,
            )
            with self.store.begin_immediate() as conn:
                state, version, _ = self.store.load_validated_snapshot(conn, run_id)
                if not isinstance(state, AwaitingCodexReviewState):
                    return TickRunReceipt(run_id=run_id, action="codex_decision_state_changed")
                max_state = apply_max_iterations_reached(state, max_event, now_text=now_text)
                self._append_terminal(
                    conn,
                    run_id=run_id,
                    event=max_event,
                    new_state=max_state,
                    version=version,
                    now=now,
                    attempt_id=attempt_id,
                )
            return TickRunReceipt(run_id=run_id, action="max_iterations_reached")

        if completion == "waiting_for_cursor_fix":
            fix_path = str(outcome.get("fix_prompt_path", "")).strip()
            fix_sha = str(outcome.get("fix_prompt_sha256", "")).strip()
            envelope_path = str(outcome.get("execution_envelope_path", "")).strip()
            envelope_sha = str(outcome.get("execution_envelope_sha256", "")).strip()
            if not fix_path or not fix_sha:
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="fix_prompt_missing",
                    summary="actionable findings require persisted fix prompt",
                )
            if not envelope_path or not envelope_sha:
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="fix_prompt_missing",
                    summary="actionable findings require persisted correction envelope",
                )
            fix_event = WaitingForCursorFixEnteredEvent(
                run_id=run_id,
                review_iteration=review_iteration,
                review_result_path=result_path,
                review_result_sha256=result_sha,
                fix_prompt_path=fix_path,
                fix_prompt_sha256=fix_sha,
                correction_envelope_path=envelope_path,
                correction_envelope_sha256=envelope_sha,
            )
            with self.store.begin_immediate() as conn:
                state, version, _ = self.store.load_validated_snapshot(conn, run_id)
                if not isinstance(state, AwaitingCodexReviewState):
                    return TickRunReceipt(run_id=run_id, action="codex_decision_state_changed")
                fix_state = apply_waiting_for_cursor_fix_entered(
                    state, fix_event, now_text=now_text
                )
                event_id = self._event_id_factory()
                sequence = self.store.next_event_sequence(conn, run_id)
                self.store.append_event(
                    conn,
                    event_id=event_id,
                    run_id=run_id,
                    sequence=sequence,
                    event=fix_event,
                    now=now,
                )
                if not self.store.compare_and_swap_state(
                    conn,
                    run_id=run_id,
                    expected_version=version,
                    new_state=fix_state,
                    now=now,
                ):
                    return TickRunReceipt(run_id=run_id, action="codex_decision_cas_lost")
                self.store.mark_attempt_ingested(conn, attempt_id=attempt_id, now=now)
                next_dispatch = self._dispatch_id_factory()
                envelope_path = correction_execution_envelope_path(review_iteration)
                if resolved_implementer_provider(fix_state.context) == "codex":
                    effect_id = RESUME_CODEX_IMPLEMENTER_EFFECT_ID
                    effect_kind = RESUME_CODEX_IMPLEMENTER_EFFECT_KIND
                    effect_payload = {
                        "iteration": review_iteration + 1,
                        "turn": "correction",
                        "prompt_path": envelope_path,
                    }
                else:
                    from ai_dev_loop.scheduler.domain.cursor_contract import (
                        RUN_CURSOR_TURN_EFFECT_ID,
                        RUN_CURSOR_TURN_EFFECT_KIND,
                    )

                    effect_id = RUN_CURSOR_TURN_EFFECT_ID
                    effect_kind = RUN_CURSOR_TURN_EFFECT_KIND
                    effect_payload = {
                        "iteration": review_iteration + 1,
                        "prompt_path": envelope_path,
                    }
                self.store.insert_effect(
                    conn,
                    dispatch_id=next_dispatch,
                    source_event_id=event_id,
                    run_id=run_id,
                    effect_id=effect_id,
                    effect_kind=effect_kind,
                    effect_payload=effect_payload,
                    available_at=now,
                    claimed_run_version=fix_state.version,
                    now=now,
                )
            return TickRunReceipt(run_id=run_id, action="waiting_for_cursor_fix")

        if completion == "completed_with_residual_risk":
            return self._complete_accepted_review(
                run_id,
                attempt_id=attempt_id,
                review_iteration=review_iteration,
                accepted_outcome="completed_with_residual_risk",
                result_path=result_path,
                result_sha=result_sha,
                now=now,
            )

        return self._complete_accepted_review(
            run_id,
            attempt_id=attempt_id,
            review_iteration=review_iteration,
            accepted_outcome="completed",
            result_path=result_path,
            result_sha=result_sha,
            now=now,
        )

    def _complete_accepted_review(
        self,
        run_id: str,
        *,
        attempt_id: str,
        review_iteration: int,
        accepted_outcome: Literal["completed", "completed_with_residual_risk"],
        result_path: str,
        result_sha: str,
        now: datetime,
    ) -> TickRunReceipt:
        with self.store.begin_immediate() as conn:
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_decision_state_changed")
            sequence_binding = state.context.sequence
            if sequence_binding is not None and self._sequence_handoff is not None:
                if sequence_binding.ordinal < sequence_binding.total_phases:
                    self._sequence_handoff.enter_checkpoint_pending(
                        conn,
                        state=state,
                        version=version,
                        accepted_outcome=accepted_outcome,
                        review_iteration=review_iteration,
                        result_path=result_path,
                        result_sha=result_sha,
                        now=now,
                        attempt_id=attempt_id,
                    )
                    return TickRunReceipt(run_id=run_id, action="checkpoint_pending")
                self._sequence_handoff.finalize_sequence(
                    conn,
                    state=state,
                    version=version,
                    accepted_outcome=accepted_outcome,
                    review_iteration=review_iteration,
                    result_path=result_path,
                    result_sha=result_sha,
                    now=now,
                    attempt_id=attempt_id,
                )
                action = (
                    "completed_with_residual_risk"
                    if accepted_outcome == "completed_with_residual_risk"
                    else "completed"
                )
                return TickRunReceipt(run_id=run_id, action=action)
            if accepted_outcome == "completed_with_residual_risk":
                residual_event = RunCompletedWithResidualRiskEvent(
                    run_id=run_id,
                    review_iteration=review_iteration,
                )
                residual_state = apply_run_completed_with_residual_risk(
                    state,
                    residual_event,
                    now_text=now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                )
                residual_state = residual_state.model_copy(
                    update={
                        "codex": residual_state.codex.model_copy(
                            update={
                                "latest_review_result_path": result_path,
                                "latest_review_result_sha256": result_sha,
                            }
                        )
                    }
                )
                self._append_terminal(
                    conn,
                    run_id=run_id,
                    event=residual_event,
                    new_state=residual_state,
                    version=version,
                    now=now,
                    attempt_id=attempt_id,
                )
                return TickRunReceipt(run_id=run_id, action="completed_with_residual_risk")
            completed_event = RunCompletedEvent(run_id=run_id, review_iteration=review_iteration)
            completed_state = apply_run_completed(
                state,
                completed_event,
                now_text=now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            )
            completed_state = completed_state.model_copy(
                update={
                    "codex": completed_state.codex.model_copy(
                        update={
                            "latest_review_result_path": result_path,
                            "latest_review_result_sha256": result_sha,
                        }
                    )
                }
            )
            self._append_terminal(
                conn,
                run_id=run_id,
                event=completed_event,
                new_state=completed_state,
                version=version,
                now=now,
                attempt_id=attempt_id,
            )
            return TickRunReceipt(run_id=run_id, action="completed")

    def block_launch_guard_failure(
        self,
        run_id: str,
        *,
        attempt_id: str,
        reason_kind: str,
        summary: str,
    ) -> TickRunReceipt:
        return self._block_review(
            run_id,
            attempt_id=attempt_id,
            reason_kind=reason_kind,
            summary=summary,
        )

    def block_implementer_launch_guard_failure(
        self,
        run_id: str,
        *,
        attempt_id: str,
        reason_kind: str,
        summary: str,
    ) -> TickRunReceipt:
        return self._block_implementer(
            run_id,
            attempt_id=attempt_id,
            reason_kind=reason_kind,
            summary=summary,
        )

    def _block_implementer(
        self,
        run_id: str,
        *,
        attempt_id: str,
        reason_kind: str,
        summary: str,
        implementer_session_id: str | None = None,
        binding_artifact_path: str | None = None,
        binding_artifact_sha256: str | None = None,
    ) -> TickRunReceipt:
        now = self._now_factory()
        with self.store.begin_immediate() as conn:
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if attempt_id:
                current_attempt = self.store.get_attempt_by_id(conn, attempt_id)
                if current_attempt is not None and int(current_attempt["ingested"]):
                    return TickRunReceipt(run_id=run_id, action="implementer_result_stale")
            if not isinstance(
                state,
                (PreflightCompleteState, WaitingForCursorFixState, WaitingCodexCapacityState),
            ):
                return TickRunReceipt(run_id=run_id, action="implementer_block_state_changed")
            if isinstance(state, WaitingCodexCapacityState):
                continuation = state.codex.capacity_continuation
                if continuation is None or continuation.role != "implementer":
                    return TickRunReceipt(run_id=run_id, action="implementer_block_state_changed")
            event = CodexImplementerBlockedEvent(
                run_id=run_id,
                block_reason_kind=reason_kind,
                block_reason_summary=summary,
                attempt_id=attempt_id or None,
                implementer_session_id_prefix=(
                    None if implementer_session_id is None else implementer_session_id[:8]
                ),
                binding_artifact_path=binding_artifact_path,
                binding_artifact_sha256=binding_artifact_sha256,
            )
            blocked = apply_codex_implementer_blocked(
                state,
                event,
                now_text=now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            )
            self._append_block(
                conn,
                run_id=run_id,
                event=event,
                new_state=blocked,
                version=version,
                now=now,
                release_reservation=reason_kind
                not in CODEX_IMPLEMENTER_RESERVATION_HOLD_BLOCK_KINDS,
            )
            if attempt_id:
                attempt = self.store.get_attempt_by_id(conn, attempt_id)
                if attempt is not None:
                    self.store.mark_attempt_ingested(conn, attempt_id=attempt_id, now=now)
        return TickRunReceipt(run_id=run_id, action="blocked", detail=reason_kind)

    def _capacity_evidence_source_from_outcome(
        self,
        outcome: dict[str, object],
    ) -> Literal["structured_error", "provider_message_limit", "post_failure_capacity_probe"]:
        raw = str(outcome.get("limit_evidence_kind", "")).strip()
        if raw == CodexLimitEvidenceKind.PROVIDER_MESSAGE_LIMIT.value:
            return "provider_message_limit"
        return "structured_error"

    def _has_provider_message_repeat_lineage(self, state: AwaitingCodexReviewState) -> bool:
        if state.codex.inferred_operational_failure_kind:
            return True
        return state.codex.capacity_evidence_source in {
            "provider_message_limit",
            "post_failure_capacity_probe",
        }

    def _maybe_authorize_automatic_routing_retry(
        self,
        tick_owner_id: str,
        tick_lease_generation: int,
        run_id: str,
    ) -> TickRunReceipt | None:
        now = self._now_factory()
        with self.store.begin_read() as conn:
            if not tick_lease_is_active(
                self.store,
                conn,
                owner_id=tick_owner_id,
                generation=tick_lease_generation,
                now=now,
            ):
                return None
            state, _, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, WaitingCodexReviewRetryState):
                return None
            if (
                state.codex.review_retry_failure_kind
                != FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT
            ):
                return None
            due_at = state.codex.routing_auto_retry_due_at
            if (
                state.codex.routing_auto_retry_eligible
                and due_at
                and due_at > encode_utc_instant(now)
            ):
                return TickRunReceipt(
                    run_id=run_id,
                    action="codex_routing_auto_retry_waiting",
                    detail=due_at,
                )
            expected_generation = state.codex.review_retry_generation

        from ai_dev_loop.scheduler.application.review_retry_authorization import (
            ReviewRetryAuthorizationRequest,
        )

        service = ReviewRetryService(
            self.store,
            self.artifacts,
            now_factory=self._now_factory,
            event_id_factory=self._event_id_factory,
        )
        request = ReviewRetryAuthorizationRequest(
            run_id=run_id,
            source="automatic",
            expected_failure_generation=expected_generation,
            tick_owner_id=tick_owner_id,
            tick_lease_generation=tick_lease_generation,
        )
        try:
            result = service.authorize_waiting_review_retry(run_id, request=request)
        except SchedulerEngineError:
            return None
        action = (
            "codex_routing_auto_retry_authorized"
            if result.changed
            else "codex_routing_auto_retry_idempotent"
        )
        return TickRunReceipt(run_id=run_id, action=action)

    def _operational_failure_from_outcome(
        self,
        outcome: dict[str, object],
        *,
        attempt: object,
    ) -> tuple[str, str] | None:
        run_id = str(outcome.get("run_id", "")).strip()
        if run_id:
            run_root = self.artifacts.run_root(run_id)
            if classify_codex_workspace_routing_timeout_from_outcome(run_root, outcome):
                return (
                    FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT,
                    "codex workspace routing discovery timed out before review",
                )
            if str(outcome.get("operational_failure_kind", "")).strip() == (
                FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT
            ):
                return (
                    "codex_routing_evidence_invalid",
                    "codex routing evidence failed authentication",
                )
        if outcome.get("timed_out"):
            return (
                "codex_review_timeout",
                "codex review timed out before producing a valid schema result",
            )
        review_block_reason = str(outcome.get("review_block_reason", "")).strip()
        if review_block_reason:
            summary = (
                "codex review output truncated before a valid schema result"
                if review_block_reason == "codex_review_output_truncated"
                else "codex review blocked before producing a valid schema result"
            )
            return review_block_reason, summary
        failure_kind = str(outcome.get("failure_kind", "")).strip()
        if failure_kind or outcome.get("parse_ok") is False:
            stderr_rel = str(attempt["stderr_artifact_path"])  # type: ignore[index]
            stderr_summary = ""
            stderr_path = self.artifacts.run_root(str(outcome.get("run_id", ""))) / stderr_rel
            if stderr_path.is_file():
                stderr_summary = stderr_path.read_text(encoding="utf-8").strip()[:240]
            return (
                failure_kind or "codex_attempt_failed",
                stderr_summary or "codex attempt failed before review outcome",
            )
        return None

    def _handle_operational_review_failure(
        self,
        run_id: str,
        *,
        attempt_id: str,
        reason_kind: str,
        summary: str,
        outcome: dict[str, object],
    ) -> TickRunReceipt:
        with self.store.begin_read() as conn:
            state, _, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_operational_state_changed")
            review_iteration = state.cursor.iteration
            bound_session = state.codex.reviewer_session_id

        bootstrap_session_id = str(outcome.get("bootstrap_session_id", "")).strip()
        if not bound_session and bootstrap_session_id:
            with self.store.begin_read() as conn:
                bind_state, _, _ = self.store.load_validated_snapshot(conn, run_id)
                if not isinstance(bind_state, AwaitingCodexReviewState):
                    return TickRunReceipt(run_id=run_id, action="codex_operational_state_changed")
            bound = self._persist_reviewer_binding(
                run_id,
                bind_state,
                bootstrap_session_id=bootstrap_session_id,
                outcome=outcome,
            )
            if isinstance(bound, TickRunReceipt):
                return bound
            bound_session = bound
        elif not bound_session:
            uncertainty = str(outcome.get("bootstrap_uncertainty_reason", "")).strip()
            if uncertainty:
                return self._handle_bootstrap_uncertainty(
                    run_id,
                    attempt_id=attempt_id,
                    uncertainty_reason=uncertainty,
                    outcome=outcome,
                )
            return self._handle_bootstrap_uncertainty(
                run_id,
                attempt_id=attempt_id,
                uncertainty_reason="missing_identity",
                outcome=outcome,
            )

        routing_auto = reason_kind == FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT
        return self._probe_then_route_review_failure(
            run_id,
            attempt_id=attempt_id,
            review_iteration=review_iteration,
            failure_kind=reason_kind,
            outcome=outcome,
            routing_auto_retry=routing_auto,
        )

    def _probe_then_route_review_failure(
        self,
        run_id: str,
        *,
        attempt_id: str,
        review_iteration: int,
        failure_kind: str,
        outcome: dict[str, object] | None = None,
        routing_auto_retry: bool = False,
    ) -> TickRunReceipt:
        with self.store.begin_read() as conn:
            state, _, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_operational_state_changed")
            codex_command = state.context.codex.command

        if outcome is not None:
            bound_session = state.codex.reviewer_session_id
            bootstrap_session_id = str(outcome.get("bootstrap_session_id", "")).strip()
            if not bound_session and bootstrap_session_id:
                bound = self._persist_reviewer_binding(
                    run_id,
                    state,
                    bootstrap_session_id=bootstrap_session_id,
                    outcome=outcome,
                )
                if isinstance(bound, TickRunReceipt):
                    return bound

        observation = self._capacity_probe.probe(codex_command)
        if observation.status == CodexCapacityStatus.EXHAUSTED:
            routing_preserve = None
            if routing_auto_retry and failure_kind == FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT:
                routing_preserve = self._routing_preserve_for_failure(
                    run_id,
                    attempt_id=attempt_id,
                    review_iteration=review_iteration,
                    probe_observation=observation,
                )
            return self._enter_inferred_capacity_wait(
                run_id,
                attempt_id=attempt_id,
                review_iteration=review_iteration,
                operational_failure_kind=failure_kind,
                routing_preserve=routing_preserve,
            )
        return self._enter_review_retry_wait(
            run_id,
            attempt_id=attempt_id,
            review_iteration=review_iteration,
            failure_kind=failure_kind,
            probe_observation=observation,
            routing_auto_retry=routing_auto_retry,
        )

    def _routing_preserve_for_failure(
        self,
        run_id: str,
        *,
        attempt_id: str,
        review_iteration: int,
        probe_observation: CodexCapacityObservation,
    ) -> dict[str, object]:
        now = self._now_factory()
        with self.store.begin_read() as conn:
            state, _, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                raise ValueError("routing preserve requires awaiting_codex_review")
            authorizations_used = state.codex.routing_auto_retry_authorizations_used
            next_generation = max(state.codex.review_retry_generation, 0) + 1
        due_text = encode_utc_instant(now + timedelta(seconds=ROUTING_AUTO_RETRY_DELAY_SECONDS))
        routing_fields = routing_auto_retry_fields_for_new_failure(
            authorizations_used=authorizations_used,
            failure_kind=FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT,
            due_at_text=due_text,
        )
        routing_fields["routing_failure_post_probe_status"] = probe_observation.status.value
        routing_fields["routing_failure_post_probe_reason"] = (
            probe_observation.reason.value if probe_observation.reason else None
        )
        routing_fields["preserved_failed_attempt_id"] = attempt_id
        routing_fields["preserved_retry_generation"] = next_generation
        routing_fields["review_iteration"] = review_iteration
        return routing_fields

    def _enter_inferred_capacity_wait(
        self,
        run_id: str,
        *,
        attempt_id: str,
        review_iteration: int,
        operational_failure_kind: str,
        routing_preserve: dict[str, object] | None = None,
    ) -> TickRunReceipt:
        now = self._now_factory()
        now_text = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        event_kwargs: dict[str, object] = {
            "run_id": run_id,
            "review_iteration": review_iteration,
            "evidence_source": "post_failure_capacity_probe",
            "operational_failure_kind": operational_failure_kind,
        }
        if routing_preserve is not None:
            event_kwargs.update(
                {
                    "preserved_failed_attempt_id": routing_preserve["preserved_failed_attempt_id"],
                    "preserved_retry_generation": routing_preserve["preserved_retry_generation"],
                    "routing_auto_retry_policy_version": routing_preserve[
                        "routing_auto_retry_policy_version"
                    ],
                    "routing_auto_retry_eligible": routing_preserve["routing_auto_retry_eligible"],
                    "routing_auto_retry_authorizations_used": routing_preserve[
                        "routing_auto_retry_authorizations_used"
                    ],
                    "routing_auto_retry_due_at": routing_preserve["routing_auto_retry_due_at"],
                    "routing_auto_retry_exhausted": routing_preserve[
                        "routing_auto_retry_exhausted"
                    ],
                    "routing_failure_post_probe_status": routing_preserve[
                        "routing_failure_post_probe_status"
                    ],
                    "routing_failure_post_probe_reason": routing_preserve[
                        "routing_failure_post_probe_reason"
                    ],
                }
            )
        event = CodexUsageCapacityDetectedEvent.model_validate(event_kwargs)
        with self.store.begin_immediate() as conn:
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_capacity_state_changed")
            if not state.codex.reviewer_session_id:
                return self._block_review(
                    run_id,
                    attempt_id=attempt_id,
                    reason_kind="codex_bootstrap_uncertain",
                    summary="capacity wait requires bound reviewer identity",
                )
            new_state = apply_codex_usage_capacity_detected(state, event, now_text=now_text)
            event_id = self._event_id_factory()
            sequence = self.store.next_event_sequence(conn, run_id)
            self.store.append_event(
                conn,
                event_id=event_id,
                run_id=run_id,
                sequence=sequence,
                event=event,
                now=now,
            )
            if not self.store.compare_and_swap_state(
                conn,
                run_id=run_id,
                expected_version=version,
                new_state=new_state,
                now=now,
            ):
                return TickRunReceipt(run_id=run_id, action="codex_capacity_cas_lost")
            self.store.mark_attempt_ingested(conn, attempt_id=attempt_id, now=now)
        return TickRunReceipt(run_id=run_id, action="waiting_codex_capacity")

    def _enter_review_retry_wait(
        self,
        run_id: str,
        *,
        attempt_id: str,
        review_iteration: int,
        failure_kind: str,
        probe_observation: CodexCapacityObservation | None = None,
        routing_auto_retry: bool = False,
    ) -> TickRunReceipt:
        now = self._now_factory()
        now_text = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        with self.store.begin_read() as conn:
            state, _, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_retry_state_changed")
            next_generation = max(state.codex.review_retry_generation, 0) + 1
            authorizations_used = state.codex.routing_auto_retry_authorizations_used
        routing_fields: dict[str, object] = {
            "routing_auto_retry_policy_version": None,
            "routing_auto_retry_eligible": False,
            "routing_auto_retry_authorizations_used": authorizations_used,
            "routing_auto_retry_due_at": None,
            "routing_auto_retry_exhausted": False,
            "routing_failure_post_probe_status": None,
            "routing_failure_post_probe_reason": None,
        }
        if routing_auto_retry and failure_kind == FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT:
            due_text = encode_utc_instant(now + timedelta(seconds=ROUTING_AUTO_RETRY_DELAY_SECONDS))
            routing_fields = routing_auto_retry_fields_for_new_failure(
                authorizations_used=authorizations_used,
                failure_kind=failure_kind,
                due_at_text=due_text,
            )
            if probe_observation is not None:
                routing_fields["routing_failure_post_probe_status"] = probe_observation.status.value
                routing_fields["routing_failure_post_probe_reason"] = (
                    probe_observation.reason.value if probe_observation.reason else None
                )
        raw_authorizations = routing_fields["routing_auto_retry_authorizations_used"]
        if not isinstance(raw_authorizations, int):
            raise TypeError("routing_auto_retry_authorizations_used must be an integer")
        recorded_authorizations = raw_authorizations
        event = CodexReviewRetryableFailureEvent(
            run_id=run_id,
            review_iteration=review_iteration,
            failure_kind=failure_kind,
            attempt_id=attempt_id,
            retry_generation=next_generation,
            routing_auto_retry_policy_version=routing_fields["routing_auto_retry_policy_version"],  # type: ignore[arg-type]
            routing_auto_retry_eligible=bool(routing_fields["routing_auto_retry_eligible"]),
            routing_auto_retry_authorizations_used=recorded_authorizations,
            routing_auto_retry_due_at=routing_fields["routing_auto_retry_due_at"],  # type: ignore[arg-type]
            routing_auto_retry_exhausted=bool(routing_fields["routing_auto_retry_exhausted"]),
            routing_failure_post_probe_status=routing_fields["routing_failure_post_probe_status"],  # type: ignore[arg-type]
            routing_failure_post_probe_reason=routing_fields["routing_failure_post_probe_reason"],  # type: ignore[arg-type]
        )
        with self.store.begin_immediate() as conn:
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_retry_state_changed")
            new_state = apply_codex_review_retryable_failure(state, event, now_text=now_text)
            event_id = self._event_id_factory()
            sequence = self.store.next_event_sequence(conn, run_id)
            self.store.append_event(
                conn,
                event_id=event_id,
                run_id=run_id,
                sequence=sequence,
                event=event,
                now=now,
            )
            if not self.store.compare_and_swap_state(
                conn,
                run_id=run_id,
                expected_version=version,
                new_state=new_state,
                now=now,
            ):
                return TickRunReceipt(run_id=run_id, action="codex_retry_cas_lost")
            self.store.mark_attempt_ingested(conn, attempt_id=attempt_id, now=now)
        return TickRunReceipt(
            run_id=run_id, action="waiting_codex_review_retry", detail=failure_kind
        )

    def _block_capacity_probe(
        self,
        run_id: str,
        *,
        tick_owner_id: str,
        tick_lease_generation: int,
        reason_kind: str,
        summary: str,
    ) -> TickRunReceipt | None:
        now = self._now_factory()
        with self.store.begin_immediate() as conn:
            if not tick_lease_is_active(
                self.store,
                conn,
                owner_id=tick_owner_id,
                generation=tick_lease_generation,
                now=now,
            ):
                return None
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, WaitingCodexCapacityState):
                return TickRunReceipt(run_id=run_id, action="codex_probe_block_state_changed")
            event = CodexReviewBlockedEvent(
                run_id=run_id,
                block_reason_kind=reason_kind,
                block_reason_summary=summary,
            )
            now_text = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            new_state = apply_codex_review_blocked(state, event, now_text=now_text)
            self._append_block(
                conn, run_id=run_id, event=event, new_state=new_state, version=version, now=now
            )
        return TickRunReceipt(run_id=run_id, action="blocked", detail=reason_kind)

    def _block_review(
        self,
        run_id: str,
        *,
        attempt_id: str,
        reason_kind: str,
        summary: str,
    ) -> TickRunReceipt:
        now = self._now_factory()
        with self.store.begin_immediate() as conn:
            state, version, _ = self.store.load_validated_snapshot(conn, run_id)
            if not isinstance(state, AwaitingCodexReviewState):
                return TickRunReceipt(run_id=run_id, action="codex_block_state_changed")
            event = CodexReviewBlockedEvent(
                run_id=run_id,
                block_reason_kind=reason_kind,
                block_reason_summary=summary,
            )
            now_text = now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            new_state = apply_codex_review_blocked(state, event, now_text=now_text)
            self._append_block(
                conn, run_id=run_id, event=event, new_state=new_state, version=version, now=now
            )
            self.store.mark_attempt_ingested(conn, attempt_id=attempt_id, now=now)
        return TickRunReceipt(run_id=run_id, action="blocked", detail=reason_kind)

    def _append_block(
        self,
        conn: object,
        *,
        run_id: str,
        event: object,
        new_state: BlockedState,
        version: int,
        now: datetime,
        release_reservation: bool = True,
    ) -> None:
        event_id = self._event_id_factory()
        sequence = self.store.next_event_sequence(conn, run_id)  # type: ignore[arg-type]
        self.store.append_event(
            conn,  # type: ignore[arg-type]
            event_id=event_id,
            run_id=run_id,
            sequence=sequence,
            event=event,  # type: ignore[arg-type]
            now=now,
        )
        self.store.compare_and_swap_state(
            conn,  # type: ignore[arg-type]
            run_id=run_id,
            expected_version=version,
            new_state=new_state,
            now=now,
        )
        if release_reservation:
            self.store.release_reservation(
                conn,  # type: ignore[arg-type]
                worktree_key=new_state.context.repository.worktree_key,
                now=now,
            )

    def _append_terminal(
        self,
        conn: object,
        *,
        run_id: str,
        event: object,
        new_state: object,
        version: int,
        now: datetime,
        attempt_id: str,
    ) -> None:
        event_id = self._event_id_factory()
        sequence = self.store.next_event_sequence(conn, run_id)  # type: ignore[arg-type]
        self.store.append_event(
            conn,  # type: ignore[arg-type]
            event_id=event_id,
            run_id=run_id,
            sequence=sequence,
            event=event,  # type: ignore[arg-type]
            now=now,
        )
        self.store.compare_and_swap_state(
            conn,  # type: ignore[arg-type]
            run_id=run_id,
            expected_version=version,
            new_state=new_state,  # type: ignore[arg-type]
            now=now,
        )
        self.store.mark_attempt_ingested(conn, attempt_id=attempt_id, now=now)  # type: ignore[arg-type]
        self.store.release_reservation(
            conn,  # type: ignore[arg-type]
            worktree_key=new_state.context.repository.worktree_key,  # type: ignore[attr-defined]
            now=now,
        )
