"""Typed application contracts for the central scheduler."""

from __future__ import annotations

from collections.abc import Callable
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, model_serializer

from ai_dev_loop.errors import AiDevLoopError, ValidationError
from ai_dev_loop.scheduler.domain.state import (
    CodexRuntimeBinding,
    CodexWorkflowCheckpoint,
    SchedulerState,
    SubmittedRunContext,
)


class AppModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SchedulerEngineErrorKind(StrEnum):
    VALIDATION = "validation"
    NOT_FOUND = "not_found"
    CONFLICT = "conflict"
    BUSY = "busy"
    SCHEMA = "schema"
    CORRUPTION = "corruption"
    INTERNAL = "internal"


class SchedulerEngineError(AiDevLoopError):
    def __init__(self, kind: SchedulerEngineErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind = kind
        if kind in {SchedulerEngineErrorKind.VALIDATION, SchedulerEngineErrorKind.SCHEMA}:
            self.exit_code = ValidationError.exit_code


def usage_statistics_corrupt() -> SchedulerEngineError:
    return SchedulerEngineError(
        SchedulerEngineErrorKind.CORRUPTION,
        "usage statistics payload is invalid",
    )


class ReservationStatus(StrEnum):
    ACTIVE = "active"
    RELEASED = "released"


class SafeNextActionKind(StrEnum):
    SCHEDULER_START = "scheduler_start"
    SCHEDULER_TICK = "scheduler_tick"
    SCHEDULER_ABORT = "scheduler_abort"
    WAIT_UNTIL = "wait_until"
    INSPECT_BLOCKED = "inspect_blocked"
    NONE = "none"


class SafeNextAction(AppModel):
    kind: SafeNextActionKind
    command: str | None = None


class SubmitResult(AppModel):
    run_id: str
    project_name: str
    state_kind: str
    reused_existing: bool
    safe_next_action: SafeNextAction


class SchedulerRunSummary(AppModel):
    run_id: str
    state_kind: str
    project_name: str
    repository_root: str
    controller_session_id_prefix: str | None
    reviewer_session_id_prefix: str | None
    review_iterations_completed: int
    max_review_iterations: int
    submitted_max_review_iterations: int | None = None
    submitted_at: str
    updated_at: str
    safe_next_action: SafeNextAction
    implementer_provider: str = "cursor"
    codex_pending_role: str | None = None
    codex_pending_turn: str | None = None
    codex_capacity_reason: str | None = None
    cursor_wait_until: str | None = None
    implementer_retry_wait_until: str | None = None
    implementer_timeout_automatic_retries: int | None = None
    implementer_timeout_retry_limit: int | None = None
    block_reason_kind: str | None = None
    codex_routing_auto_retry_eligible: bool | None = None
    codex_routing_auto_retry_due_at: str | None = None
    codex_routing_auto_retry_authorizations_used: int | None = None
    codex_routing_auto_retry_limit: int | None = None
    codex_routing_failure_post_probe_status: str | None = None
    codex_routing_failure_post_probe_reason: str | None = None
    sequence_id_prefix: str | None = None
    sequence_ordinal: int | None = None
    sequence_total_phases: int | None = None
    sdk_no_progress_category: str | None = None
    sdk_no_progress_action: str | None = None
    sdk_no_progress_consumed: int | None = None
    sdk_no_progress_due_at: str | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_no_progress(
        self,
        handler: Callable[[object], dict[str, object]],
    ) -> dict[str, object]:
        payload = handler(self)
        if payload.get("sdk_no_progress_category") is None:
            payload.pop("sdk_no_progress_category", None)
            payload.pop("sdk_no_progress_action", None)
            payload.pop("sdk_no_progress_consumed", None)
            payload.pop("sdk_no_progress_due_at", None)
        return payload


class SchedulerStatusResult(AppModel):
    summary: SchedulerRunSummary
    idempotency_key_prefix: str
    worktree_key_prefix: str
    capacity_holder_run_id: str | None = None
    last_event_kind: str | None = None


class StartResult(AppModel):
    run_id: str
    state_kind: str
    changed: bool
    idempotent_replay: bool
    safe_next_action: SafeNextAction


class TickRunReceipt(AppModel):
    run_id: str
    action: str
    detail: str | None = None


class TickReceipt(AppModel):
    tick_owner_id: str
    lease_generation: int
    visited_runs: int
    run_receipts: tuple[TickRunReceipt, ...]
    lease_acquired: bool
    safe_next_action: SafeNextAction


class AbortProcessAction(StrEnum):
    NONE = "none"
    TERMINATED = "terminated"
    REFUSED = "refused"
    UNAVAILABLE = "unavailable"


class AbortResult(AppModel):
    run_id: str
    state_kind: str
    abort_persisted: bool
    idempotent_replay: bool
    process_action: AbortProcessAction
    termination_pending: bool = False
    safe_next_action: SafeNextAction


HARD_HISTORY_MAX = 200
DEFAULT_TIMELINE_LIMIT = 50
HARD_TIMELINE_MAX = 200

REVIEW_COMPLETION_EVENT_KINDS = (
    "waiting_for_cursor_fix_entered",
    "run_completed",
    "run_completed_with_residual_risk",
    "max_iterations_reached",
)


class HistoryEntry(AppModel):
    sequence: int
    event_kind: str
    created_at: str
    safe_detail: str


class HistoryResult(AppModel):
    run_id: str
    order: str
    limit: int
    truncated: bool
    entries: tuple[HistoryEntry, ...]


class TimelineEntry(AppModel):
    iteration: int
    phase: str
    phase_attempt: int
    status: str
    launch_requested_at: str | None
    completed_at: str | None
    observed_duration_seconds: float | None
    sdk_wait_stage: str = "unknown"
    sdk_wait_elapsed_seconds: str = "unknown"
    sdk_wait_waiting_for_initial_response: str = "unknown"


class TimelineResult(AppModel):
    run_id: str
    order: str
    limit: int
    truncated: bool
    entries: tuple[TimelineEntry, ...]


class ControllerSchedulerCandidate(AppModel):
    run_id: str
    state_kind: str
    project_name: str
    repository_root: str
    submitted_at: str
    updated_at: str
    safe_next_action: SafeNextAction
    capacity_holder_run_id: str | None
    last_event_kind: str | None
    reviewer_session_id_prefix: str | None = None
    controller_session_id_prefix: str | None = None
    review_iterations_completed: int = 0
    max_review_iterations: int = 0
    cursor_wait_until: str | None = None
    block_reason_kind: str | None = None


def queued_safe_next_action(run_id: str) -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_START,
        command=f"ai_dev_loop scheduler start {run_id}",
    )


def authorized_safe_next_action() -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_TICK,
        command="ai_dev_loop scheduler tick",
    )


def admitted_safe_next_action() -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_TICK,
        command="ai_dev_loop scheduler tick",
    )


def active_cursor_safe_next_action() -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_TICK,
        command="ai_dev_loop scheduler tick",
    )


def awaiting_codex_review_safe_next_action() -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_TICK,
        command="ai_dev_loop scheduler tick",
    )


def waiting_codex_review_retry_safe_next_action(
    run_id: str,
    *,
    routing_auto_retry_eligible: bool = False,
    routing_auto_retry_due_at: str | None = None,
    routing_auto_retry_exhausted: bool = False,
    routing_auto_retry_authorizations_used: int | None = None,
) -> SafeNextAction:
    if routing_auto_retry_eligible and routing_auto_retry_due_at:
        from ai_dev_loop.scheduler.domain.codex_routing_policy import (
            ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS,
        )

        limit = ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS
        used = (
            routing_auto_retry_authorizations_used
            if routing_auto_retry_authorizations_used is not None
            else 0
        )
        return SafeNextAction(
            kind=SafeNextActionKind.SCHEDULER_TICK,
            command=(
                "ai_dev_loop scheduler tick "
                f"(automatic Codex routing retry {used}/{limit} scheduled for "
                f"{routing_auto_retry_due_at}; same reviewer and frozen inputs)."
            ),
        )
    if routing_auto_retry_exhausted:
        return SafeNextAction(
            kind=SafeNextActionKind.SCHEDULER_TICK,
            command=(
                f"ai_dev_loop scheduler review retry {run_id} "
                "(automatic routing retries exhausted; manual authorization required)."
            ),
        )
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_TICK,
        command=(
            f"ai_dev_loop scheduler review retry {run_id} "
            "(authorize Codex review retry; tick launches the attempt)."
        ),
    )


def waiting_codex_capacity_safe_next_action(
    run_id: str | None = None,
    *,
    capacity_role: str = "reviewer",
) -> SafeNextAction:
    if capacity_role == "implementer":
        return SafeNextAction(
            kind=SafeNextActionKind.SCHEDULER_TICK,
            command=(
                "ai_dev_loop scheduler tick "
                "(waiting for Codex implementer capacity; an available probe resumes the "
                "exact pending implementation turn automatically)."
            ),
        )
    retry_hint = ""
    if run_id:
        retry_hint = (
            f" Or run `ai_dev_loop scheduler review retry {run_id}` to authorize "
            "a same-reviewer retry when capacity is available."
        )
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_TICK,
        command=(
            "ai_dev_loop scheduler tick "
            "(waiting for Codex account capacity; no reset timer is scheduled)."
            f"{retry_hint}"
        ),
    )


def waiting_for_cursor_fix_safe_next_action() -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_TICK,
        command="ai_dev_loop scheduler tick",
    )


def terminal_review_safe_next_action() -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.NONE,
        command=None,
    )


def max_iterations_reached_safe_next_action(run_id: str) -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.NONE,
        command=(
            f"ai_dev_loop scheduler extend {run_id} "
            "--max-review-iterations <higher-total> "
            "(authorize a higher review ceiling; tick schedules the correction)."
        ),
    )


def aborted_safe_next_action() -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.NONE,
        command=None,
    )


def aborted_pending_termination_safe_next_action(run_id: str) -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_ABORT,
        command=(
            f"Scheduler abort termination is still pending for run {run_id}. "
            f"Retry with ai_dev_loop scheduler abort {run_id} after verifying the "
            "owned unit is inactive. Do not relaunch or advance the run."
        ),
    )


def aborted_pending_resource_cleanup_safe_next_action(run_id: str) -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_TICK,
        command=(
            f"Aborted run {run_id} still holds scheduler capacity or reservation. "
            "Run ai_dev_loop scheduler tick to finalize cleanup. "
            "Do not relaunch or advance the run."
        ),
    )


def blocked_safe_next_action(
    run_id: str, *, block_reason_kind: str | None = None
) -> SafeNextAction:
    from ai_dev_loop.runners.codex_failure import is_operational_review_block_kind

    detail = block_reason_kind or "blocked"
    if block_reason_kind in {"cursor_failure", "codex_implementer_failure"}:
        return SafeNextAction(
            kind=SafeNextActionKind.SCHEDULER_TICK,
            command=(
                f"ai_dev_loop scheduler implementer-retry {run_id} --force "
                "(authenticate and publish one recovery successor; tick dispatches it)."
            ),
        )
    if block_reason_kind == "codex_implementer_not_implemented":
        return SafeNextAction(
            kind=SafeNextActionKind.INSPECT_BLOCKED,
            command=(
                f"Codex implementer selection for run {run_id} is frozen, but "
                "implementation dispatch is not available in this phase. "
                "No implementer process was launched. Inspect scheduler status "
                f"{run_id}."
            ),
        )
    if block_reason_kind and is_operational_review_block_kind(block_reason_kind):
        return SafeNextAction(
            kind=SafeNextActionKind.SCHEDULER_TICK,
            command=(
                f"ai_dev_loop scheduler review retry {run_id} "
                "(authorize same-reviewer review recovery; tick launches the attempt)."
            ),
        )
    return SafeNextAction(
        kind=SafeNextActionKind.INSPECT_BLOCKED,
        command=(
            f"Inspect protected scheduler artifacts for run {run_id} "
            f"(block_reason_kind={detail}). No automatic retry is available."
        ),
    )


def waiting_usage_limit_safe_next_action(wait_until: str) -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.WAIT_UNTIL,
        command=(
            f"Wait until {wait_until}, then run ai_dev_loop scheduler tick "
            "(verified usage-limit retry only)."
        ),
    )


def scheduler_abort_safe_next_action(run_id: str) -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_ABORT,
        command=f"ai_dev_loop scheduler abort {run_id}",
    )


def safe_next_action_for_state_kind(
    state_kind: str,
    run_id: str,
    *,
    cursor_wait_until: str | None = None,
    implementer_retry_wait_until: str | None = None,
    block_reason_kind: str | None = None,
) -> SafeNextAction:
    if block_reason_kind == "codex_implementer_timeout_retry":
        return SafeNextAction(
            kind=(
                SafeNextActionKind.WAIT_UNTIL
                if implementer_retry_wait_until
                else SafeNextActionKind.NONE
            ),
            command=f"ai_dev_loop scheduler implementer-retry {run_id}",
        )
    if block_reason_kind == "cursor_timeout_retry":
        return SafeNextAction(
            kind=SafeNextActionKind.WAIT_UNTIL if cursor_wait_until else SafeNextActionKind.NONE,
            command=f"ai_dev_loop scheduler cursor-retry {run_id}",
        )
    if state_kind == "queued":
        return queued_safe_next_action(run_id)
    if state_kind == "authorized":
        return authorized_safe_next_action()
    if state_kind in {
        "admitted",
        "preflight_complete",
        "cursor_ready",
    }:
        return active_cursor_safe_next_action()
    if state_kind == "waiting_usage_limit":
        if cursor_wait_until:
            return waiting_usage_limit_safe_next_action(cursor_wait_until)
        return active_cursor_safe_next_action()
    if state_kind == "waiting_codex_capacity":
        return waiting_codex_capacity_safe_next_action(run_id)
    if state_kind == "waiting_codex_review_retry":
        return waiting_codex_review_retry_safe_next_action(run_id)
    if state_kind == "awaiting_codex_review":
        return awaiting_codex_review_safe_next_action()
    if state_kind == "waiting_for_cursor_fix":
        return waiting_for_cursor_fix_safe_next_action()
    if state_kind == "checkpoint_pending":
        return checkpoint_pending_safe_next_action()
    if state_kind == "max_iterations_reached":
        return max_iterations_reached_safe_next_action(run_id)
    if state_kind in {"completed", "completed_with_residual_risk"}:
        return terminal_review_safe_next_action()
    if state_kind == "aborted":
        return aborted_safe_next_action()
    if state_kind == "blocked":
        return blocked_safe_next_action(run_id, block_reason_kind=block_reason_kind)
    return blocked_safe_next_action(run_id)


def redacted_session_prefix(session_id: str) -> str:
    if len(session_id) <= 12:
        return session_id
    return f"{session_id[:8]}…{session_id[-4:]}"


def redacted_controller_prefix(controller_session_id: str | None) -> str | None:
    if controller_session_id is None:
        return None
    return redacted_session_prefix(controller_session_id)


def review_budget_from_state(
    state: SchedulerState,
    *,
    ledger_reviews_completed: int | None = None,
    effective_max_review_iterations: int | None = None,
) -> tuple[int, int]:
    submitted_max = state.context.workflow.max_review_iterations
    max_reviews = (
        effective_max_review_iterations
        if effective_max_review_iterations is not None
        else submitted_max
    )
    codex = getattr(state, "codex", None)
    if codex is not None:
        return int(getattr(codex, "reviews_completed", 0) or 0), max_reviews
    if ledger_reviews_completed is not None:
        return ledger_reviews_completed, max_reviews
    return 0, max_reviews


def bound_reviewer_session_id_from_state(state: SchedulerState) -> str | None:
    codex = getattr(state, "codex", None)
    if codex is None:
        return None
    reviewer_session_id = getattr(codex, "reviewer_session_id", None)
    if reviewer_session_id is None:
        return None
    return str(reviewer_session_id)


def reviewer_session_id_prefix_for_projection(
    context: SubmittedRunContext,
    *,
    bound_reviewer_session_id: str | None = None,
) -> str | None:
    if isinstance(context.codex, CodexRuntimeBinding):
        return redacted_session_prefix(context.codex.session_id)
    if bound_reviewer_session_id:
        return redacted_session_prefix(bound_reviewer_session_id)
    return None


def _apply_codex_routing_projection(
    codex: object,
    projection: dict[str, str | None],
    *,
    block_reason_from_failure_kind: bool,
) -> None:
    from ai_dev_loop.scheduler.domain.codex_routing_policy import (
        FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT,
        ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS,
    )
    from ai_dev_loop.scheduler.domain.state import CodexWorkflowCheckpoint

    if not isinstance(codex, CodexWorkflowCheckpoint):
        return
    routing_origin = (
        codex.review_retry_failure_kind == FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT
        or codex.inferred_operational_failure_kind == FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT
        or codex.routing_auto_retry_eligible
        or codex.routing_auto_retry_due_at is not None
        or codex.routing_auto_retry_exhausted
        or codex.routing_failure_post_probe_status is not None
    )
    if not routing_origin:
        return
    projection["codex_routing_auto_retry_eligible"] = (
        "true" if codex.routing_auto_retry_eligible else "false"
    )
    projection["codex_routing_auto_retry_due_at"] = codex.routing_auto_retry_due_at
    projection["codex_routing_auto_retry_authorizations_used"] = str(
        codex.routing_auto_retry_authorizations_used
    )
    projection["codex_routing_auto_retry_limit"] = str(ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS)
    projection["codex_routing_failure_post_probe_status"] = codex.routing_failure_post_probe_status
    projection["codex_routing_failure_post_probe_reason"] = codex.routing_failure_post_probe_reason
    if block_reason_from_failure_kind and codex.review_retry_failure_kind:
        projection["block_reason_kind"] = codex.review_retry_failure_kind


def scheduler_status_projection_from_state(state: object) -> dict[str, str | None]:
    from ai_dev_loop.scheduler.domain.state import (
        BlockedState,
        CursorReadyState,
        PreflightCompleteState,
        WaitingCodexCapacityState,
        WaitingCodexReviewRetryState,
        WaitingForCursorFixState,
        WaitingUsageLimitState,
    )

    projection: dict[str, str | None] = {
        "codex_pending_role": None,
        "codex_pending_turn": None,
        "codex_capacity_reason": None,
        "cursor_wait_until": None,
        "implementer_retry_wait_until": None,
        "implementer_timeout_automatic_retries": None,
        "implementer_timeout_retry_limit": None,
        "block_reason_kind": None,
        "codex_routing_auto_retry_eligible": None,
        "codex_routing_auto_retry_due_at": None,
        "codex_routing_auto_retry_authorizations_used": None,
        "codex_routing_auto_retry_limit": None,
        "codex_routing_failure_post_probe_status": None,
        "codex_routing_failure_post_probe_reason": None,
    }
    if isinstance(state, WaitingUsageLimitState):
        projection["cursor_wait_until"] = state.cursor.wait_until
    if (
        isinstance(state, (CursorReadyState, WaitingForCursorFixState))
        and state.cursor.timeout_attempt_id
    ):
        projection["cursor_wait_until"] = state.cursor.wait_until
        projection["block_reason_kind"] = "cursor_timeout_retry"
    if isinstance(state, BlockedState):
        projection["block_reason_kind"] = state.block_reason_kind
    if isinstance(state, (WaitingCodexReviewRetryState, WaitingCodexCapacityState)):
        _apply_codex_routing_projection(
            state.codex,
            projection,
            block_reason_from_failure_kind=isinstance(state, WaitingCodexReviewRetryState),
        )
    if isinstance(state, WaitingCodexCapacityState):
        continuation = state.codex.capacity_continuation
        projection["codex_pending_role"] = "reviewer" if continuation is None else continuation.role
        projection["codex_pending_turn"] = "review" if continuation is None else continuation.turn
        projection["codex_capacity_reason"] = "capacity_unavailable_or_exhausted"
    codex = getattr(state, "codex", None)
    timeout = (
        codex.implementer_timeout_continuation
        if isinstance(codex, CodexWorkflowCheckpoint)
        else None
    )
    if timeout is not None and isinstance(
        state,
        (PreflightCompleteState, WaitingForCursorFixState, WaitingCodexCapacityState),
    ):
        projection["implementer_retry_wait_until"] = timeout.wait_until
        projection["implementer_timeout_automatic_retries"] = str(timeout.automatic_retries)
        projection["implementer_timeout_retry_limit"] = "3"
        if not isinstance(state, WaitingCodexCapacityState):
            projection["block_reason_kind"] = "codex_implementer_timeout_retry"
    return projection


def summary_from_context(
    *,
    run_id: str,
    state_kind: str,
    submitted_at: str,
    updated_at: str,
    context: SubmittedRunContext,
    safe_next_action: SafeNextAction | None = None,
    bound_reviewer_session_id: str | None = None,
    review_iterations_completed: int | None = None,
    max_review_iterations: int | None = None,
    submitted_max_review_iterations: int | None = None,
    codex_pending_role: str | None = None,
    codex_pending_turn: str | None = None,
    codex_capacity_reason: str | None = None,
    cursor_wait_until: str | None = None,
    implementer_retry_wait_until: str | None = None,
    implementer_timeout_automatic_retries: int | None = None,
    implementer_timeout_retry_limit: int | None = None,
    block_reason_kind: str | None = None,
    codex_routing_auto_retry_eligible: bool | None = None,
    codex_routing_auto_retry_due_at: str | None = None,
    codex_routing_auto_retry_authorizations_used: int | None = None,
    codex_routing_auto_retry_limit: int | None = None,
    codex_routing_failure_post_probe_status: str | None = None,
    codex_routing_failure_post_probe_reason: str | None = None,
    sdk_no_progress_category: str | None = None,
    sdk_no_progress_action: str | None = None,
    sdk_no_progress_consumed: int | None = None,
    sdk_no_progress_due_at: str | None = None,
) -> SchedulerRunSummary:
    reviewer_prefix = reviewer_session_id_prefix_for_projection(
        context,
        bound_reviewer_session_id=bound_reviewer_session_id,
    )
    action = safe_next_action or safe_next_action_for_state_kind(
        state_kind,
        run_id,
        cursor_wait_until=cursor_wait_until,
        implementer_retry_wait_until=implementer_retry_wait_until,
        block_reason_kind=block_reason_kind,
    )
    sequence_binding = context.sequence
    return SchedulerRunSummary(
        run_id=run_id,
        state_kind=state_kind,
        project_name=context.project_name,
        implementer_provider="cursor"
        if context.implementer is None
        else context.implementer.provider,
        codex_pending_role=codex_pending_role,
        codex_pending_turn=codex_pending_turn,
        codex_capacity_reason=codex_capacity_reason,
        repository_root=context.repository.root,
        controller_session_id_prefix=redacted_controller_prefix(
            context.controller.controller_session_id
        ),
        reviewer_session_id_prefix=reviewer_prefix,
        review_iterations_completed=(
            review_iterations_completed if review_iterations_completed is not None else 0
        ),
        max_review_iterations=(
            max_review_iterations
            if max_review_iterations is not None
            else context.workflow.max_review_iterations
        ),
        submitted_max_review_iterations=submitted_max_review_iterations,
        submitted_at=submitted_at,
        updated_at=updated_at,
        safe_next_action=action,
        cursor_wait_until=cursor_wait_until,
        implementer_retry_wait_until=implementer_retry_wait_until,
        implementer_timeout_automatic_retries=implementer_timeout_automatic_retries,
        implementer_timeout_retry_limit=implementer_timeout_retry_limit,
        block_reason_kind=block_reason_kind,
        codex_routing_auto_retry_eligible=codex_routing_auto_retry_eligible,
        codex_routing_auto_retry_due_at=codex_routing_auto_retry_due_at,
        codex_routing_auto_retry_authorizations_used=codex_routing_auto_retry_authorizations_used,
        codex_routing_auto_retry_limit=codex_routing_auto_retry_limit,
        codex_routing_failure_post_probe_status=codex_routing_failure_post_probe_status,
        codex_routing_failure_post_probe_reason=codex_routing_failure_post_probe_reason,
        sequence_id_prefix=(
            sequence_binding.sequence_id[:8] if sequence_binding is not None else None
        ),
        sequence_ordinal=sequence_binding.ordinal if sequence_binding is not None else None,
        sequence_total_phases=(
            sequence_binding.total_phases if sequence_binding is not None else None
        ),
        sdk_no_progress_category=sdk_no_progress_category,
        sdk_no_progress_action=sdk_no_progress_action,
        sdk_no_progress_consumed=sdk_no_progress_consumed,
        sdk_no_progress_due_at=sdk_no_progress_due_at,
    )


class SequenceEntrySummary(AppModel):
    implementer_provider: str = "cursor"
    ordinal: int
    phase_name: str
    planned_run_id_prefix: str
    commit_message_present: bool
    materialized: bool = False
    materialized_run_id_prefix: str | None = None
    accepted_outcome: str | None = None
    residual_risk: bool = False
    checkpoint_commit_sha256_prefix: str | None = None
    cancelled: bool = False
    attempt_count: int = 0
    accepted_run_id_prefix: str | None = None
    accepted_attempt_kind: str | None = None
    attempt_kind_labels: tuple[str, ...] = ()


class SequenceAggregateCounts(AppModel):
    planned: int
    materialized: int
    accepted: int
    residual_risk: int
    checkpointed: int
    cancelled: int
    remaining: int
    attempts: int = 0


class SequencePrepareResult(AppModel):
    sequence_id: str
    name: str
    state_kind: str
    entry_count: int
    reused_existing: bool
    safe_next_action: SafeNextAction


class SequenceStatusResult(AppModel):
    current_implementer_provider: str | None = None
    codex_pending_role: str | None = None
    codex_pending_turn: str | None = None
    codex_capacity_reason: str | None = None
    implementer_retry_wait_until: str | None = None
    implementer_timeout_automatic_retries: int | None = None
    implementer_timeout_retry_limit: int | None = None
    sequence_id: str
    name: str
    state_kind: str
    project_name: str
    repository_root: str
    entry_count: int
    current_ordinal: int | None
    current_run_id: str | None = None
    current_run_state_kind: str | None = None
    current_phase_name: str | None = None
    residual_risk: bool | None = None
    residual_risk_ordinals: tuple[int, ...] = ()
    block_reason_kind: str | None = None
    abort_reason: str | None = None
    finalized_at: str | None = None
    completion_report_sha256_prefix: str | None = None
    prepared_at: str
    updated_at: str
    started_at: str | None = None
    idempotency_key_prefix: str
    entries: tuple[SequenceEntrySummary, ...]
    aggregate_counts: SequenceAggregateCounts | None = None
    safe_next_action: SafeNextAction


class SequenceAbortResult(AppModel):
    sequence_id: str
    state_kind: str
    abort_persisted: bool
    idempotent_replay: bool
    run_abort_process_action: AbortProcessAction
    run_termination_pending: bool = False
    safe_next_action: SafeNextAction


class SequenceStartResult(AppModel):
    sequence_id: str
    run_id: str
    sequence_state_kind: str
    run_state_kind: str
    current_ordinal: int
    entry_count: int
    current_phase_name: str
    changed: bool
    idempotent_replay: bool
    safe_next_action: SafeNextAction


def prepared_sequence_start_next_action(sequence_id: str) -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_START,
        command=f"ai_dev_loop scheduler sequence start {sequence_id}",
    )


def prepared_sequence_safe_next_action(sequence_id: str) -> SafeNextAction:
    return prepared_sequence_start_next_action(sequence_id)


SEQUENCE_CHECKPOINT_BOUNDARY_RUN_STATE_KINDS = frozenset(
    {
        "completed",
        "completed_with_residual_risk",
    }
)


def sequence_exposes_checkpoint_boundary(
    *,
    run_state_kind: str,
    current_ordinal: int,
    total_phases: int,
) -> bool:
    return (
        run_state_kind in SEQUENCE_CHECKPOINT_BOUNDARY_RUN_STATE_KINDS
        and current_ordinal < total_phases
    )


def active_sequence_safe_next_action(
    *,
    sequence_id: str,
    run_safe_action: SafeNextAction,
) -> SafeNextAction:
    if run_safe_action.kind is SafeNextActionKind.SCHEDULER_TICK:
        return SafeNextAction(
            kind=SafeNextActionKind.SCHEDULER_TICK,
            command=(
                f"Active sequence {sequence_id} is waiting on materialized run progress. "
                f"{run_safe_action.command}"
            ),
        )
    return run_safe_action


def checkpoint_pending_safe_next_action() -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_TICK,
        command=(
            "ai_dev_loop scheduler tick "
            "(sequence checkpoint reconciliation and handoff in progress)."
        ),
    )


def awaiting_finalization_sequence_safe_next_action(sequence_id: str) -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.INSPECT_BLOCKED,
        command=(
            f"Sequence {sequence_id} is awaiting finalization. Inspect staged final-phase "
            f"changes with ai_dev_loop scheduler sequence status {sequence_id}. "
            "Final commit, push, and PR remain operator actions."
        ),
    )


def blocked_sequence_safe_next_action(
    sequence_id: str,
    *,
    block_reason_kind: str | None = None,
    current_run_id: str | None = None,
    run_block_reason_kind: str | None = None,
) -> SafeNextAction:
    from ai_dev_loop.runners.codex_failure import is_operational_review_block_kind

    detail = block_reason_kind or "blocked"
    operational_kind = run_block_reason_kind or (
        block_reason_kind if is_operational_review_block_kind(block_reason_kind or "") else None
    )
    if current_run_id and operational_kind and is_operational_review_block_kind(operational_kind):
        return SafeNextAction(
            kind=SafeNextActionKind.SCHEDULER_TICK,
            command=(
                f"Sequence {sequence_id} is blocked on an operational review failure "
                f"({operational_kind}). Run ai_dev_loop scheduler review retry {current_run_id} "
                "to authorize same-reviewer recovery for the current phase, then tick."
            ),
        )
    return SafeNextAction(
        kind=SafeNextActionKind.INSPECT_BLOCKED,
        command=(
            f"Sequence {sequence_id} is blocked ({detail}). Inspect materialized runs and "
            "protected artifacts. No automatic retry or successor materialization is available."
        ),
    )


def aborted_sequence_safe_next_action(sequence_id: str) -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.NONE,
        command=(
            f"Sequence {sequence_id} was aborted. Later planned phases were cancelled without "
            "creating scheduler runs."
        ),
    )


def abort_pending_sequence_safe_next_action(sequence_id: str) -> SafeNextAction:
    return SafeNextAction(
        kind=SafeNextActionKind.SCHEDULER_TICK,
        command=(
            f"Sequence {sequence_id} abort is pending. Run ai_dev_loop scheduler tick to "
            "reconcile the active run abort."
        ),
    )
