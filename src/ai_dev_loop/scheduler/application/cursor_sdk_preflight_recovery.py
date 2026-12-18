"""Read-only proof and correction checkpoint for an SDK preflight timeout.

This is local unsent evidence, never a fabricated native reconciliation. Only
manual forced recovery may publish it; no Cursor API is called here.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from ai_dev_loop.paths import cursor_conversation_key
from ai_dev_loop.runners.git import git_diff_cached_patch_bytes
from ai_dev_loop.scheduler.application.cursor_evidence import CursorEvidenceError
from ai_dev_loop.scheduler.application.cursor_recovery_evidence import (
    _admission_checkpoint_from_events,
    _ArtifactReader,
    _attempt_row_matches_completion,
    _authenticate_correction_turn_evidence,
    _authenticate_frozen_submitted_bindings,
    _cursor_attempt_outcome,
    _fix_evidence_from_waiting,
    _load_all_verified_events,
    _resolve_codex_attempt_for_correction_review,
    _review_budget_for_blocked_run,
)
from ai_dev_loop.scheduler.application.review_recovery import _parse_event_row
from ai_dev_loop.scheduler.domain.cursor_contract import (
    RUN_CURSOR_TURN_EFFECT_KIND,
    cursor_sdk_attempt_events_rel,
    cursor_sdk_attempt_journal_rel,
    cursor_sdk_attempt_metadata_rel,
)
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkPreflightUnsentProofV1
from ai_dev_loop.scheduler.domain.events import (
    AttemptCompletedEvent,
    CodexReviewerBoundEvent,
    CursorSdkAgentCreatedEvent,
    CursorSdkTurnCompletedEvent,
    CursorTurnBlockedEvent,
    StagingCompletedEvent,
    WaitingForCursorFixEnteredEvent,
)
from ai_dev_loop.scheduler.domain.sequence import BlockedSequenceState
from ai_dev_loop.scheduler.domain.state import (
    BlockedState,
    CodexWorkflowCheckpoint,
    CursorSdkBinding,
    CursorSdkRuntimeBinding,
    CursorWorkflowCheckpoint,
    WaitingForCursorFixState,
)
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore
from ai_dev_loop.state import sha256_bytes

PREFLIGHT_UNSENT_PROOF_REL = "cursor/sdk-recovery/preflight-unsent-v1.json"


class PreflightRecoveryError(CursorEvidenceError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def require_preflight_recovery_idle(
    store: SqliteSchedulerStore, conn: sqlite3.Connection, state: BlockedState
) -> None:
    if (
        store.get_nonterminal_attempt_for_run(conn, state.run_id) is not None
        or store.has_abort_requested_for_run(conn, state.run_id)
        or store.has_unresolved_abort_hold(conn, state.run_id)
        or store.has_checkpoint_reconciliation_hold(conn, state.run_id)
        or store.has_pending_effects_for_run(conn, state.run_id)
        or conn.execute(
            "SELECT 1 FROM scheduler_effects WHERE run_id=? AND status='claimed' LIMIT 1",
            (state.run_id,),
        ).fetchone()
        is not None
    ):
        raise PreflightRecoveryError(
            "ineligible_pending_termination",
            "Preflight recovery requires termination and no pending effects or aborts.",
        )
    sequence_binding = state.context.sequence
    if sequence_binding is not None:
        if store.has_sequence_abort_requested_for_run(
            conn, run_id=state.run_id, sequence_id=sequence_binding.sequence_id
        ):
            raise PreflightRecoveryError(
                "ineligible_sequence_aborted",
                "Sequence abort was requested before preflight recovery.",
            )
        sequence = store.load_validated_sequence_state(conn, sequence_binding.sequence_id)
        if (
            not isinstance(sequence, BlockedSequenceState)
            or sequence.current_run_id != state.run_id
            or sequence.current_ordinal != sequence_binding.ordinal
        ):
            raise PreflightRecoveryError(
                "ineligible_sequence_leaf", "Source is not the current blocked sequence leaf."
            )
    active = store.get_active_reservation(conn, state.context.repository.worktree_key)
    if active is not None and str(active["run_id"]) != state.run_id:
        raise PreflightRecoveryError(
            "ineligible_reservation_conflict", "Another run owns the repository reservation."
        )


def preflight_unsent_authority(
    store: SqliteSchedulerStore,
    artifacts: _ArtifactReader,
    conn: sqlite3.Connection,
    state: BlockedState,
    *,
    verify_current_patch: bool,
) -> CursorSdkPreflightUnsentProofV1:
    """Reuse the frozen turn-authority shape without creating reconciliation rows.

    Its canonical bytes are the separately named preflight-unsent proof. At
    successor creation also compare the live staged patch. Downstream immutable
    authentication deliberately does not compare an index the agents now own.
    """
    if state.block_reason_kind != "cursor_sdk_preflight_failed" or not isinstance(
        state.context.cursor, CursorSdkBinding
    ):
        raise PreflightRecoveryError(
            "ineligible_block_reason", "Expected a Cursor SDK preflight block."
        )
    events, complete = _load_all_verified_events(store, conn, state.run_id)
    if not complete:
        raise PreflightRecoveryError(
            "corrupt_preflight_history", "Incomplete preflight event history."
        )
    parsed = [(row, _parse_event_row(row)) for row in events]
    blocks = [(row, event) for row, event in parsed if isinstance(event, CursorTurnBlockedEvent)]
    if not blocks or blocks[-1][1].block_reason_kind != state.block_reason_kind:
        raise PreflightRecoveryError(
            "corrupt_preflight_history", "No matching decisive preflight block."
        )
    block_row, _ = blocks[-1]
    before = [
        (row, event) for row, event in parsed if int(row["sequence"]) < int(block_row["sequence"])
    ]
    completions = [
        (row, event) for row, event in before if isinstance(event, AttemptCompletedEvent)
    ]
    if not completions:
        raise PreflightRecoveryError(
            "corrupt_preflight_attempt", "Missing completed preflight attempt."
        )
    completed_row, completed = completions[-1]
    assert isinstance(completed, AttemptCompletedEvent)
    if not _attempt_row_matches_completion(store, conn, state.run_id, completed):
        raise PreflightRecoveryError(
            "ineligible_pending_termination",
            "Preflight attempt is not an ingested terminal failure.",
        )
    attempt = store.get_attempt_by_id(conn, completed.attempt_id)
    assert attempt is not None
    binding, outcome = _cursor_attempt_outcome(
        store, artifacts, conn, run_id=state.run_id, attempt_id=completed.attempt_id
    )
    failure = outcome.get("sdk_failure")
    if (
        outcome.get("failure_kind") != "cursor_sdk_preflight_failed"
        or not isinstance(failure, dict)
        or failure.get("code") != "timeout"
        or failure.get("operation") != "preflight"
    ):
        raise PreflightRecoveryError(
            "ineligible_preflight_not_timeout", "SDK failure is not a preflight timeout."
        )
    root = artifacts.run_root(state.run_id)
    journal = root / cursor_sdk_attempt_journal_rel(completed.attempt_id)
    if journal.exists() or journal.is_symlink():
        raise PreflightRecoveryError(
            "ineligible_preflight_dispatch_exists",
            "A dispatch journal exists for the failed attempt.",
        )
    iteration = binding.get("iteration")
    if isinstance(iteration, bool) or not isinstance(iteration, int) or iteration < 2:
        raise PreflightRecoveryError(
            "ineligible_preflight_not_correction",
            "Only a persisted correction checkpoint is supported.",
        )
    metadata_path = cursor_sdk_attempt_metadata_rel(iteration, completed.attempt_id)
    events_path = cursor_sdk_attempt_events_rel(iteration, completed.attempt_id)
    if outcome.get("metadata_path") != metadata_path or outcome.get("events_path") != events_path:
        raise PreflightRecoveryError(
            "corrupt_preflight_capture", "Preflight capture paths disagree with the failed attempt."
        )
    metadata = json.loads(
        artifacts.read_verified_bytes(
            state.run_id, metadata_path, expected_sha256=str(outcome.get("metadata_sha256", ""))
        )
    )
    capture = artifacts.read_verified_bytes(
        state.run_id, events_path, expected_sha256=str(outcome.get("events_sha256", ""))
    )
    if (
        not isinstance(metadata, dict)
        or "native_run_id" not in metadata
        or metadata["native_run_id"] is not None
        or outcome.get("native_run_id") is not None
        or metadata.get("runtime") != "sdk-local"
        or binding.get("runtime") != "sdk-local"
        or outcome.get("iteration") != iteration
        or metadata.get("events_stored_bytes") != 0
        or outcome.get("events_stored_bytes") != 0
        or metadata.get("events_path") != events_path
        or metadata.get("events_sha256") != sha256_bytes(capture)
        or metadata.get("events_truncated") is not False
        or outcome.get("events_truncated") is not False
        or capture
    ):
        raise PreflightRecoveryError(
            "ineligible_preflight_capture_not_empty",
            "Preflight capture does not prove an unsent turn.",
        )
    checkpoint_events = [
        (row, event)
        for row, event in before
        if int(row["sequence"]) < int(completed_row["sequence"])
    ]
    waits = [
        (row, event)
        for row, event in checkpoint_events
        if isinstance(event, WaitingForCursorFixEnteredEvent)
    ]
    stages = [
        (row, event) for row, event in checkpoint_events if isinstance(event, StagingCompletedEvent)
    ]
    agents = [
        event for _, event in checkpoint_events if isinstance(event, CursorSdkAgentCreatedEvent)
    ]
    reviewers = [
        event for _, event in checkpoint_events if isinstance(event, CodexReviewerBoundEvent)
    ]
    turns = [
        event for _, event in checkpoint_events if isinstance(event, CursorSdkTurnCompletedEvent)
    ]
    if (
        not waits
        or not stages
        or not agents
        or not reviewers
        or not turns
        or not state.authorized_at
    ):
        raise PreflightRecoveryError(
            "corrupt_preflight_checkpoint", "Missing persisted correction checkpoint evidence."
        )
    wait_row, wait = waits[-1]
    stage_row, stage = stages[-1]
    agent, reviewer, turn = agents[-1], reviewers[-1], turns[-1]
    assert isinstance(wait, WaitingForCursorFixEnteredEvent)
    assert isinstance(stage, StagingCompletedEvent)
    if (
        wait.review_iteration != iteration - 1
        or stage.iteration != wait.review_iteration
        or turn.iteration != stage.iteration
        or int(stage_row["sequence"]) >= int(wait_row["sequence"])
        or any(event.run_id != state.run_id for event in (wait, stage, agent, reviewer, turn))
        or binding.get("effect_kind") != RUN_CURSOR_TURN_EFFECT_KIND
        or binding.get("repository_root") != state.context.repository.root
        or binding.get("prompt_path") != wait.correction_envelope_path
        or binding.get("prompt_sha256") != wait.correction_envelope_sha256
        or binding.get("staged_patch_path") != stage.staged_patch_path
        or binding.get("staged_patch_sha256") != stage.staged_patch_sha256
        or binding.get("fix_prompt_path") != wait.fix_prompt_path
        or binding.get("fix_prompt_sha256") != wait.fix_prompt_sha256
    ):
        raise PreflightRecoveryError(
            "corrupt_preflight_checkpoint", "Correction, staging and failed invocation disagree."
        )
    checkpoint = _admission_checkpoint_from_events(
        events,
        authorized_at=state.authorized_at,
        authorized_controller_session_id=state.authorized_controller_session_id,
    )
    if checkpoint is None:
        raise PreflightRecoveryError("corrupt_preflight_checkpoint", "Missing worktree admission.")
    artifacts.read_verified_bytes(
        state.run_id,
        checkpoint.admission_status_artifact_path,
        expected_sha256=checkpoint.admission_status_sha256,
    )
    _authenticate_frozen_submitted_bindings(
        artifacts, evidence_run_id=state.run_id, context=state.context
    )
    identity = json.loads(
        artifacts.read_verified_bytes(
            state.run_id,
            agent.identity_artifact_path,
            expected_sha256=agent.identity_artifact_sha256,
        )
    )
    if (
        not isinstance(identity, dict)
        or identity.get("runtime") != "sdk-local"
        or identity.get("agent_id") != agent.agent_id
        or metadata.get("agent_id") != agent.agent_id
        or binding.get("agent_id") != agent.agent_id
        or binding.get("identity_artifact_path") != agent.identity_artifact_path
        or binding.get("identity_artifact_sha256") != agent.identity_artifact_sha256
    ):
        raise PreflightRecoveryError(
            "corrupt_preflight_identity", "SDK agent identity disagrees with persisted evidence."
        )
    owner = str(identity.get("conversation_owner_run_id", ""))
    key = str(identity.get("conversation_key", ""))
    if (
        key != cursor_conversation_key(owner)
        or key != agent.conversation_key
        or any(
            binding.get(field) != value
            for field, value in (("conversation_owner_run_id", owner), ("conversation_key", key))
        )
    ):
        raise PreflightRecoveryError(
            "corrupt_preflight_identity",
            "SDK conversation ownership disagrees with persisted evidence.",
        )
    artifacts.read_verified_bytes(
        state.run_id, agent.journal_path, expected_sha256=agent.journal_sha256
    )
    artifacts.read_verified_bytes(
        state.run_id, turn.journal_path, expected_sha256=turn.journal_sha256
    )
    fix = _fix_evidence_from_waiting(wait, causal_sequence=int(wait_row["sequence"]))
    review_attempt = _resolve_codex_attempt_for_correction_review(
        store,
        conn,
        events,
        fix_owner_run_id=state.run_id,
        fix=fix,
        block_sequence=int(block_row["sequence"]),
        artifacts=artifacts,
    )
    proof, review_path, review_sha = _authenticate_correction_turn_evidence(
        store,
        artifacts,
        fix=fix,
        b_owner_run_id=state.run_id,
        reviewer_bound=reviewer,
        staging_event=stage,
        staging_owner_run_id=state.run_id,
        codex_attempt=review_attempt,
        cursor_iteration=iteration,
    )
    if (review_path, review_sha) != (wait.review_result_path, wait.review_result_sha256):
        raise PreflightRecoveryError(
            "corrupt_preflight_checkpoint",
            "Review result disagrees with the correction checkpoint.",
        )
    patch = artifacts.read_verified_bytes(
        state.run_id, stage.staged_patch_path, expected_sha256=stage.staged_patch_sha256
    )
    if (
        verify_current_patch
        and git_diff_cached_patch_bytes(Path(state.context.repository.root)) != patch
    ):
        raise PreflightRecoveryError(
            "ineligible_preflight_staged_patch_mismatch",
            "Current staged patch differs from the reviewed checkpoint.",
        )
    reviews, ceiling = _review_budget_for_blocked_run(store, artifacts, conn, state)
    if reviews != wait.review_iteration or ceiling <= reviews:
        raise PreflightRecoveryError(
            "ineligible_preflight_review_budget",
            "Review budget disagrees with the correction checkpoint.",
        )
    sdk_config = state.context.cursor
    sdk = CursorSdkRuntimeBinding(
        schema_version=identity["schema_version"],
        conversation_owner_run_id=owner,
        conversation_key=key,
        agent_id=agent.agent_id,
        native_run_id=turn.native_run_id,
        identity_artifact_path=agent.identity_artifact_path,
        identity_artifact_sha256=agent.identity_artifact_sha256,
        latest_journal_path=turn.journal_path,
        latest_journal_sha256=turn.journal_sha256,
        store_backend=sdk_config.store_backend,
        native_store_layout_version=sdk_config.native_store_layout_version,
    )
    source_turn = WaitingForCursorFixState(
        run_id=state.run_id,
        version=state.version,
        submitted_at=state.submitted_at,
        updated_at=str(wait_row["created_at"]),
        idempotency_key=state.idempotency_key,
        context=state.context,
        checkpoint=checkpoint,
        cursor=CursorWorkflowCheckpoint(
            iteration=iteration,
            sdk=sdk,
            original_prompt_path=state.context.plan_prompt.prompt_artifact_path,
            original_prompt_sha256=state.context.plan_prompt.prompt_sha256,
            staged_patch_path=stage.staged_patch_path,
            staged_patch_sha256=stage.staged_patch_sha256,
        ),
        codex=CodexWorkflowCheckpoint(
            review_iteration=wait.review_iteration,
            reviews_completed=reviews,
            reviewer_session_id=proof.session_id,
            binding_artifact_path=proof.binding_artifact_path,
            binding_artifact_sha256=proof.binding_artifact_sha256,
            latest_fix_prompt_path=wait.fix_prompt_path,
            latest_fix_prompt_sha256=wait.fix_prompt_sha256,
            latest_correction_envelope_path=wait.correction_envelope_path,
            latest_correction_envelope_sha256=wait.correction_envelope_sha256,
            latest_review_result_path=review_path,
            latest_review_result_sha256=review_sha,
        ),
    )
    return CursorSdkPreflightUnsentProofV1(
        run_id=state.run_id,
        source_attempt_id=completed.attempt_id,
        source_dispatch_id=completed.dispatch_id,
        turn_kind="correction",
        iteration=iteration,
        conversation_owner_run_id=owner,
        conversation_key=key,
        agent_id=agent.agent_id,
        prompt_path=wait.correction_envelope_path,
        prompt_sha256=wait.correction_envelope_sha256,
        source_journal_path=turn.journal_path,
        source_journal_sha256=turn.journal_sha256,
        identity_artifact_path=agent.identity_artifact_path,
        identity_artifact_sha256=agent.identity_artifact_sha256,
        source_state=source_turn.model_dump(mode="json"),
        reviews_completed=reviews,
        submitted_max_review_iterations=state.context.workflow.max_review_iterations,
        effective_review_ceiling=ceiling,
        failure_class="timeout",
        metadata_path=metadata_path,
        metadata_sha256=str(outcome["metadata_sha256"]),
        events_path=events_path,
        events_sha256=str(outcome["events_sha256"]),
        completion_envelope_sha256=str(attempt["completion_envelope_sha256"]),
    )
