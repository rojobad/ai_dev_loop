"""Scheduler journal event models."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Literal

from pydantic import (
    Discriminator,
    Field,
    Tag,
    TypeAdapter,
    field_validator,
    model_serializer,
    model_validator,
)

from ai_dev_loop.scheduler.domain.admission_contract import (
    ADMISSION_BLOCKED_EVENT_KIND,
    ADMISSION_EVENT_KIND,
)
from ai_dev_loop.scheduler.domain.codex_routing_policy import (
    FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT,
    ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS,
    ROUTING_AUTO_RETRY_POLICY_VERSION,
    ROUTING_FAILURE_POST_PROBE_REASONS,
)
from ai_dev_loop.scheduler.domain.common import (
    DomainModel,
    NonEmptyStr,
    Sha256Hex,
    UuidSessionId,
    encode_utc_instant,
)

SUBMITTED_EVENT_KIND = "run_submitted"
AUTHORIZED_EVENT_KIND = "run_authorized"
TIMER_FIRED_EVENT_KIND = "timer_fired"
SYNTHETIC_EFFECT_COMPLETED_EVENT_KIND = "synthetic_effect_completed"
ATTEMPT_LAUNCH_REQUESTED_EVENT_KIND = "attempt_launch_requested"
ATTEMPT_COMPLETED_EVENT_KIND = "attempt_completed"
ATTEMPT_UNCERTAIN_EVENT_KIND = "attempt_uncertain"
TICK_STALE_REJECTED_EVENT_KIND = "tick_stale_rejected"
PREFLIGHT_COMPLETED_EVENT_KIND = "preflight_completed"
PREFLIGHT_BLOCKED_EVENT_KIND = "preflight_blocked"
IMPLEMENTER_DISPATCH_BLOCKED_EVENT_KIND = "implementer_dispatch_blocked"
CURSOR_CHAT_CREATED_EVENT_KIND = "cursor_chat_created"
CURSOR_INITIAL_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND = "cursor_initial_recovery_successor_created"
CODEX_IMPLEMENTER_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND = (
    "codex_implementer_recovery_successor_created"
)
CURSOR_CHAT_BLOCKED_EVENT_KIND = "cursor_chat_blocked"
CURSOR_TURN_COMPLETED_EVENT_KIND = "cursor_turn_completed"
CURSOR_TURN_BLOCKED_EVENT_KIND = "cursor_turn_blocked"
CURSOR_SDK_AGENT_CREATED_EVENT_KIND = "cursor_sdk_agent_created"
CURSOR_SDK_TURN_COMPLETED_EVENT_KIND = "cursor_sdk_turn_completed"
CURSOR_SDK_RECONCILIATION_REQUESTED_EVENT_KIND = "cursor_sdk_reconciliation_requested"
CURSOR_SDK_RECONCILED_EVENT_KIND = "cursor_sdk_reconciled"
CURSOR_SDK_RECONCILED_V2_EVENT_KIND = "cursor_sdk_reconciled_v2"
CURSOR_USAGE_LIMIT_DETECTED_EVENT_KIND = "cursor_usage_limit_detected"
STAGING_COMPLETED_EVENT_KIND = "staging_completed"
STAGING_BLOCKED_EVENT_KIND = "staging_blocked"
AWAITING_CODEX_REVIEW_EVENT_KIND = "awaiting_codex_review_entered"
CODEX_REVIEWER_BOUND_EVENT_KIND = "codex_reviewer_bound"
CODEX_IMPLEMENTER_TURN_COMPLETED_EVENT_KIND = "codex_implementer_turn_completed"
CODEX_IMPLEMENTER_BLOCKED_EVENT_KIND = "codex_implementer_blocked"
CODEX_BOOTSTRAP_UNCERTAIN_EVENT_KIND = "codex_bootstrap_uncertain"
CODEX_REVIEW_SCHEDULED_EVENT_KIND = "codex_review_scheduled"
CODEX_REVIEW_COMPLETED_EVENT_KIND = "codex_review_completed"
CODEX_REVIEW_BLOCKED_EVENT_KIND = "codex_review_blocked"
CODEX_USAGE_CAPACITY_DETECTED_EVENT_KIND = "codex_usage_capacity_detected"
CODEX_CAPACITY_AVAILABLE_EVENT_KIND = "codex_capacity_available"
CODEX_CAPACITY_RETRY_AUTHORIZED_EVENT_KIND = "codex_capacity_retry_authorized"
CODEX_REVIEW_RETRYABLE_FAILURE_EVENT_KIND = "codex_review_retryable_failure"
CODEX_REVIEW_RETRY_REQUESTED_EVENT_KIND = "codex_review_retry_requested"
CODEX_REVIEW_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND = "codex_review_recovery_successor_created"
WAITING_FOR_CURSOR_FIX_EVENT_KIND = "waiting_for_cursor_fix_entered"
RUN_COMPLETED_EVENT_KIND = "run_completed"
RUN_COMPLETED_WITH_RESIDUAL_RISK_EVENT_KIND = "run_completed_with_residual_risk"
SEQUENCE_CHECKPOINT_REQUESTED_EVENT_KIND = "sequence_checkpoint_requested"
SEQUENCE_CHECKPOINT_COMMITTED_EVENT_KIND = "sequence_checkpoint_committed"
SEQUENCE_HANDOFF_COMPLETED_EVENT_KIND = "sequence_handoff_completed"
SEQUENCE_FINALIZED_EVENT_KIND = "sequence_finalized"
SEQUENCE_ABORT_REQUESTED_EVENT_KIND = "sequence_abort_requested"
SEQUENCE_ABORTED_EVENT_KIND = "sequence_aborted"
SEQUENCE_BLOCKED_EVENT_KIND = "sequence_blocked"
MAX_ITERATIONS_REACHED_EVENT_KIND = "max_iterations_reached"
REVIEW_BUDGET_EXTENDED_EVENT_KIND = "review_budget_extended"
ABORT_REQUESTED_EVENT_KIND = "abort_requested"
RUN_ABORTED_EVENT_KIND = "run_aborted"
ATTEMPT_RESULT_STALE_EVENT_KIND = "attempt_result_stale"


class CursorTimeoutRetryEvent(DomainModel):
    kind: Literal["cursor_timeout_retry"] = "cursor_timeout_retry"
    run_id: NonEmptyStr
    attempt_id: NonEmptyStr
    iteration: int = Field(ge=1)
    automatic_retries: int = Field(ge=0, le=3)
    action: Literal["automatic", "manual", "exhausted"]
    available_at: NonEmptyStr | None = None


class CursorSdkNoProgressAuthorizedEvent(DomainModel):
    """Safe audit that a terminal SDK no-progress turn reserved or refused continuation."""

    kind: Literal["cursor_sdk_no_progress_authorized"] = "cursor_sdk_no_progress_authorized"
    run_id: NonEmptyStr
    attempt_id: NonEmptyStr
    category: Literal["cursor_sdk_resume_no_progress"] = "cursor_sdk_resume_no_progress"
    action: Literal["automatic", "exhausted", "manual"]
    consumed_count: int | None = None
    due_at: NonEmptyStr | None = None

    @field_validator("consumed_count", mode="before")
    @classmethod
    def strict_consumed_count(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("consumed_count must be a JSON integer")
        if value not in (0, 1):
            raise ValueError("consumed_count must be 0 or 1")
        return value


class CodexImplementerTimeoutRetryEvent(DomainModel):
    kind: Literal["codex_implementer_timeout_retry"] = "codex_implementer_timeout_retry"
    run_id: NonEmptyStr
    attempt_id: NonEmptyStr
    iteration: int = Field(ge=1)
    turn: Literal["initial", "correction"]
    retry_generation: int = Field(ge=1)
    automatic_retries: int = Field(ge=0, le=3)
    action: Literal["automatic", "manual", "exhausted"]
    available_at: NonEmptyStr | None = None


class RunSubmittedEvent(DomainModel):
    kind: str = Field(default=SUBMITTED_EVENT_KIND)
    run_id: str
    idempotency_key: Sha256Hex
    worktree_key: Sha256Hex
    reused_existing: bool

    @field_validator("kind")
    @classmethod
    def kind_is_run_submitted(cls, value: str) -> str:
        if value != SUBMITTED_EVENT_KIND:
            raise ValueError("kind must be run_submitted")
        return value


class RunAuthorizedEvent(DomainModel):
    kind: str = Field(default=AUTHORIZED_EVENT_KIND)
    run_id: str
    controller_session_id: UuidSessionId | None = None
    idempotent_replay: bool

    @field_validator("kind")
    @classmethod
    def kind_is_run_authorized(cls, value: str) -> str:
        if value != AUTHORIZED_EVENT_KIND:
            raise ValueError("kind must be run_authorized")
        return value


class WorktreeAdmittedEvent(DomainModel):
    kind: str = Field(default=ADMISSION_EVENT_KIND)
    run_id: str
    admission_status_artifact_path: NonEmptyStr
    admission_status_sha256: Sha256Hex
    resolved_root: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_worktree_admitted(cls, value: str) -> str:
        if value != ADMISSION_EVENT_KIND:
            raise ValueError("kind must be worktree_admitted")
        return value


class WorktreeAdmissionBlockedEvent(DomainModel):
    kind: str = Field(default=ADMISSION_BLOCKED_EVENT_KIND)
    run_id: str
    block_reason_kind: NonEmptyStr
    block_reason_summary: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_worktree_admission_blocked(cls, value: str) -> str:
        if value != ADMISSION_BLOCKED_EVENT_KIND:
            raise ValueError("kind must be worktree_admission_blocked")
        return value


class TimerFiredEvent(DomainModel):
    kind: str = Field(default=TIMER_FIRED_EVENT_KIND)
    run_id: str
    timer_id: str
    target_effect_id: str
    expected_run_version: int

    @field_validator("kind")
    @classmethod
    def kind_is_timer_fired(cls, value: str) -> str:
        if value != TIMER_FIRED_EVENT_KIND:
            raise ValueError("kind must be timer_fired")
        return value


class SyntheticEffectCompletedEvent(DomainModel):
    kind: str = Field(default=SYNTHETIC_EFFECT_COMPLETED_EVENT_KIND)
    run_id: str
    effect_id: str
    dispatch_id: str
    claim_id: str

    @field_validator("kind")
    @classmethod
    def kind_is_synthetic_effect_completed(cls, value: str) -> str:
        if value != SYNTHETIC_EFFECT_COMPLETED_EVENT_KIND:
            raise ValueError("kind must be synthetic_effect_completed")
        return value


class AttemptLaunchRequestedEvent(DomainModel):
    kind: str = Field(default=ATTEMPT_LAUNCH_REQUESTED_EVENT_KIND)
    run_id: str
    attempt_id: str
    dispatch_id: str
    claim_id: str
    unit_identity: str
    launch_nonce: str
    launch_intent_sha256: str

    @field_validator("kind")
    @classmethod
    def kind_is_attempt_launch_requested(cls, value: str) -> str:
        if value != ATTEMPT_LAUNCH_REQUESTED_EVENT_KIND:
            raise ValueError("kind must be attempt_launch_requested")
        return value


class AttemptCompletedEvent(DomainModel):
    kind: str = Field(default=ATTEMPT_COMPLETED_EVENT_KIND)
    run_id: str
    attempt_id: str
    dispatch_id: str
    claim_id: str
    completion_fence_id: str
    termination_class: NonEmptyStr
    exit_code: int

    @field_validator("kind")
    @classmethod
    def kind_is_attempt_completed(cls, value: str) -> str:
        if value != ATTEMPT_COMPLETED_EVENT_KIND:
            raise ValueError("kind must be attempt_completed")
        return value


class AttemptUncertainEvent(DomainModel):
    kind: str = Field(default=ATTEMPT_UNCERTAIN_EVENT_KIND)
    run_id: str
    attempt_id: str
    dispatch_id: str
    claim_id: str
    safe_summary: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_attempt_uncertain(cls, value: str) -> str:
        if value != ATTEMPT_UNCERTAIN_EVENT_KIND:
            raise ValueError("kind must be attempt_uncertain")
        return value


class TickStaleRejectedEvent(DomainModel):
    kind: str = Field(default=TICK_STALE_REJECTED_EVENT_KIND)
    run_id: str
    rejection_kind: NonEmptyStr
    safe_summary: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_tick_stale_rejected(cls, value: str) -> str:
        if value != TICK_STALE_REJECTED_EVENT_KIND:
            raise ValueError("kind must be tick_stale_rejected")
        return value


class PreflightCompletedEvent(DomainModel):
    kind: str = Field(default=PREFLIGHT_COMPLETED_EVENT_KIND)
    run_id: str

    @field_validator("kind")
    @classmethod
    def kind_is_preflight_completed(cls, value: str) -> str:
        if value != PREFLIGHT_COMPLETED_EVENT_KIND:
            raise ValueError("kind must be preflight_completed")
        return value


class PreflightBlockedEvent(DomainModel):
    kind: str = Field(default=PREFLIGHT_BLOCKED_EVENT_KIND)
    run_id: str
    block_reason_kind: NonEmptyStr
    block_reason_summary: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_preflight_blocked(cls, value: str) -> str:
        if value != PREFLIGHT_BLOCKED_EVENT_KIND:
            raise ValueError("kind must be preflight_blocked")
        return value


class ImplementerDispatchBlockedEvent(DomainModel):
    kind: str = Field(default=IMPLEMENTER_DISPATCH_BLOCKED_EVENT_KIND)
    run_id: str
    block_reason_kind: NonEmptyStr
    block_reason_summary: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_implementer_dispatch_blocked(cls, value: str) -> str:
        if value != IMPLEMENTER_DISPATCH_BLOCKED_EVENT_KIND:
            raise ValueError("kind must be implementer_dispatch_blocked")
        return value


class CursorSdkReconciliationRequestedEvent(DomainModel):
    kind: Literal["cursor_sdk_reconciliation_requested"] = "cursor_sdk_reconciliation_requested"
    run_id: NonEmptyStr
    recovery_key: Sha256Hex
    source_attempt_id: NonEmptyStr
    source_dispatch_id: NonEmptyStr


class CursorSdkReconciledEvent(DomainModel):
    kind: Literal["cursor_sdk_reconciled"] = "cursor_sdk_reconciled"
    run_id: NonEmptyStr
    recovery_key: Sha256Hex
    source_attempt_id: NonEmptyStr
    reconciliation_attempt_id: NonEmptyStr
    outcome: Literal[
        "terminal_recovered",
        "continuation_ready",
        "ambiguous_missing",
        "ambiguous_multiple",
        "native_unavailable",
        "abort_reconciled",
    ]
    record_path: NonEmptyStr
    record_sha256: Sha256Hex


class CursorSdkReconciledEventV2(DomainModel):
    """Versioned reconciliation event for a decision v1 records cannot represent."""

    kind: Literal["cursor_sdk_reconciled_v2"] = "cursor_sdk_reconciled_v2"
    schema_version: Literal[2] = 2
    run_id: NonEmptyStr
    recovery_key: Sha256Hex
    source_attempt_id: NonEmptyStr
    reconciliation_attempt_id: NonEmptyStr
    outcome: Literal["prompt_unsent"]
    record_path: NonEmptyStr
    record_sha256: Sha256Hex


class CursorInitialRecoverySuccessorCreatedEvent(DomainModel):
    """Successor created for a failed initial standalone Cursor turn."""

    kind: str = Field(default=CURSOR_INITIAL_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND)
    source_run_id: str
    successor_run_id: str
    recovery_key: NonEmptyStr
    failed_attempt_id: NonEmptyStr
    iteration: int

    recovery_reason: Literal["preflight_unsent"] | None = None

    @model_serializer(mode="wrap")
    def serialize_recovery_event(
        self, handler: Callable[[CursorInitialRecoverySuccessorCreatedEvent], dict[str, object]]
    ) -> dict[str, object]:
        data = handler(self)
        if self.recovery_reason is None:
            data.pop("recovery_reason", None)
        return data

    @field_validator("kind")
    @classmethod
    def kind_is_cursor_initial_recovery_successor_created(cls, value: str) -> str:
        if value != CURSOR_INITIAL_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND:
            raise ValueError("kind must be cursor_initial_recovery_successor_created")
        return value

    @field_validator("iteration", mode="before")
    @classmethod
    def iteration_is_strict_int(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("iteration must be a JSON integer")
        if value < 1:
            raise ValueError("iteration must be >= 1")
        return value


class CodexImplementerRecoverySuccessorCreatedEvent(DomainModel):
    """Successor created for one authenticated Codex implementer failure."""

    kind: str = Field(default=CODEX_IMPLEMENTER_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND)
    source_run_id: NonEmptyStr
    successor_run_id: NonEmptyStr
    recovery_key: Sha256Hex
    failed_attempt_id: NonEmptyStr
    turn: Literal["initial", "correction"]
    iteration: int = Field(ge=1)

    @field_validator("kind")
    @classmethod
    def kind_is_codex_implementer_recovery_successor_created(cls, value: str) -> str:
        if value != CODEX_IMPLEMENTER_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND:
            raise ValueError("kind must be codex_implementer_recovery_successor_created")
        return value

    @field_validator("iteration", mode="before")
    @classmethod
    def iteration_is_strict_int(cls, value: object) -> object:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("iteration must be a JSON integer")
        if value < 1:
            raise ValueError("iteration must be >= 1")
        return value


class CursorChatCreatedEvent(DomainModel):
    kind: str = Field(default=CURSOR_CHAT_CREATED_EVENT_KIND)
    run_id: str
    chat_id: UuidSessionId
    chat_artifact_path: NonEmptyStr
    chat_artifact_sha256: Sha256Hex

    @field_validator("kind")
    @classmethod
    def kind_is_cursor_chat_created(cls, value: str) -> str:
        if value != CURSOR_CHAT_CREATED_EVENT_KIND:
            raise ValueError("kind must be cursor_chat_created")
        return value


class CursorChatBlockedEvent(DomainModel):
    kind: str = Field(default=CURSOR_CHAT_BLOCKED_EVENT_KIND)
    run_id: str
    block_reason_kind: NonEmptyStr
    block_reason_summary: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_cursor_chat_blocked(cls, value: str) -> str:
        if value != CURSOR_CHAT_BLOCKED_EVENT_KIND:
            raise ValueError("kind must be cursor_chat_blocked")
        return value


class CursorTurnCompletedEvent(DomainModel):
    kind: str = Field(default=CURSOR_TURN_COMPLETED_EVENT_KIND)
    run_id: str
    iteration: int
    cursor_output_fingerprint_path: NonEmptyStr
    cursor_output_fingerprint_sha256: Sha256Hex

    @field_validator("kind")
    @classmethod
    def kind_is_cursor_turn_completed(cls, value: str) -> str:
        if value != CURSOR_TURN_COMPLETED_EVENT_KIND:
            raise ValueError("kind must be cursor_turn_completed")
        return value


class CursorSdkAgentCreatedEvent(DomainModel):
    kind: Literal["cursor_sdk_agent_created"] = "cursor_sdk_agent_created"
    schema_version: Literal[1] = 1
    run_id: NonEmptyStr
    agent_id: NonEmptyStr
    conversation_key: Sha256Hex
    identity_artifact_path: NonEmptyStr
    identity_artifact_sha256: Sha256Hex
    journal_path: NonEmptyStr
    journal_sha256: Sha256Hex


class CursorSdkTurnCompletedEvent(DomainModel):
    kind: Literal["cursor_sdk_turn_completed"] = "cursor_sdk_turn_completed"
    schema_version: Literal[1] = 1
    run_id: NonEmptyStr
    iteration: int = Field(ge=1)
    native_run_id: NonEmptyStr
    journal_path: NonEmptyStr
    journal_sha256: Sha256Hex
    cursor_output_fingerprint_path: NonEmptyStr
    cursor_output_fingerprint_sha256: Sha256Hex


class CursorTurnBlockedEvent(DomainModel):
    kind: str = Field(default=CURSOR_TURN_BLOCKED_EVENT_KIND)
    run_id: str
    block_reason_kind: NonEmptyStr
    block_reason_summary: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_cursor_turn_blocked(cls, value: str) -> str:
        if value != CURSOR_TURN_BLOCKED_EVENT_KIND:
            raise ValueError("kind must be cursor_turn_blocked")
        return value


class CursorUsageLimitDetectedEvent(DomainModel):
    kind: str = Field(default=CURSOR_USAGE_LIMIT_DETECTED_EVENT_KIND)
    run_id: str
    iteration: int
    wait_until: NonEmptyStr
    usage_limit_fingerprint_path: NonEmptyStr
    usage_limit_fingerprint_sha256: Sha256Hex
    continuation_envelope_path: NonEmptyStr
    continuation_envelope_sha256: Sha256Hex

    @field_validator("kind")
    @classmethod
    def kind_is_cursor_usage_limit_detected(cls, value: str) -> str:
        if value != CURSOR_USAGE_LIMIT_DETECTED_EVENT_KIND:
            raise ValueError("kind must be cursor_usage_limit_detected")
        return value


class StagingCompletedEvent(DomainModel):
    kind: str = Field(default=STAGING_COMPLETED_EVENT_KIND)
    run_id: str
    iteration: int
    staged_patch_path: NonEmptyStr
    staged_patch_sha256: Sha256Hex

    @field_validator("kind")
    @classmethod
    def kind_is_staging_completed(cls, value: str) -> str:
        if value != STAGING_COMPLETED_EVENT_KIND:
            raise ValueError("kind must be staging_completed")
        return value


class StagingBlockedEvent(DomainModel):
    kind: str = Field(default=STAGING_BLOCKED_EVENT_KIND)
    run_id: str
    block_reason_kind: NonEmptyStr
    block_reason_summary: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_staging_blocked(cls, value: str) -> str:
        if value != STAGING_BLOCKED_EVENT_KIND:
            raise ValueError("kind must be staging_blocked")
        return value


class AwaitingCodexReviewEnteredEvent(DomainModel):
    kind: str = Field(default=AWAITING_CODEX_REVIEW_EVENT_KIND)
    run_id: str

    @field_validator("kind")
    @classmethod
    def kind_is_awaiting_codex_review_entered(cls, value: str) -> str:
        if value != AWAITING_CODEX_REVIEW_EVENT_KIND:
            raise ValueError("kind must be awaiting_codex_review_entered")
        return value


class CodexReviewerBoundEvent(DomainModel):
    kind: str = Field(default=CODEX_REVIEWER_BOUND_EVENT_KIND)
    run_id: str
    reviewer_session_id_prefix: NonEmptyStr
    binding_artifact_path: NonEmptyStr
    binding_artifact_sha256: Sha256Hex

    @field_validator("kind")
    @classmethod
    def kind_is_codex_reviewer_bound(cls, value: str) -> str:
        if value != CODEX_REVIEWER_BOUND_EVENT_KIND:
            raise ValueError("kind must be codex_reviewer_bound")
        return value


class CodexImplementerTurnCompletedEvent(DomainModel):
    kind: str = Field(default=CODEX_IMPLEMENTER_TURN_COMPLETED_EVENT_KIND)
    run_id: str
    iteration: int = Field(ge=1)
    turn: Literal["initial", "correction"]
    implementer_session_id_prefix: NonEmptyStr
    binding_artifact_path: NonEmptyStr
    binding_artifact_sha256: Sha256Hex

    @field_validator("kind")
    @classmethod
    def kind_is_codex_implementer_turn_completed(cls, value: str) -> str:
        if value != CODEX_IMPLEMENTER_TURN_COMPLETED_EVENT_KIND:
            raise ValueError("kind must be codex_implementer_turn_completed")
        return value


class CodexImplementerBlockedEvent(DomainModel):
    kind: str = Field(default=CODEX_IMPLEMENTER_BLOCKED_EVENT_KIND)
    run_id: str
    block_reason_kind: NonEmptyStr
    block_reason_summary: NonEmptyStr
    attempt_id: NonEmptyStr | None = None
    implementer_session_id_prefix: NonEmptyStr | None = None
    binding_artifact_path: NonEmptyStr | None = None
    binding_artifact_sha256: Sha256Hex | None = None

    @model_serializer(mode="wrap")
    def omit_historical_optional_authority(
        self,
        handler: Callable[[CodexImplementerBlockedEvent], dict[str, object]],
    ) -> dict[str, object]:
        data = handler(self)
        for field in (
            "attempt_id",
            "implementer_session_id_prefix",
            "binding_artifact_path",
            "binding_artifact_sha256",
        ):
            if getattr(self, field) is None:
                data.pop(field, None)
        return data

    @model_validator(mode="after")
    def binding_is_complete(self) -> CodexImplementerBlockedEvent:
        binding = (
            self.implementer_session_id_prefix,
            self.binding_artifact_path,
            self.binding_artifact_sha256,
        )
        if any(value is None for value in binding) and any(value is not None for value in binding):
            raise ValueError("implementer blocked binding must be complete or absent")
        return self

    @field_validator("kind")
    @classmethod
    def kind_is_codex_implementer_blocked(cls, value: str) -> str:
        if value != CODEX_IMPLEMENTER_BLOCKED_EVENT_KIND:
            raise ValueError("kind must be codex_implementer_blocked")
        return value


class CodexBootstrapUncertainEvent(DomainModel):
    kind: str = Field(default=CODEX_BOOTSTRAP_UNCERTAIN_EVENT_KIND)
    run_id: str
    uncertainty_reason: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_codex_bootstrap_uncertain(cls, value: str) -> str:
        if value != CODEX_BOOTSTRAP_UNCERTAIN_EVENT_KIND:
            raise ValueError("kind must be codex_bootstrap_uncertain")
        return value


class CodexReviewScheduledEvent(DomainModel):
    kind: str = Field(default=CODEX_REVIEW_SCHEDULED_EVENT_KIND)
    run_id: str
    review_iteration: int
    effect_kind: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_codex_review_scheduled(cls, value: str) -> str:
        if value != CODEX_REVIEW_SCHEDULED_EVENT_KIND:
            raise ValueError("kind must be codex_review_scheduled")
        return value


class CodexReviewCompletedEvent(DomainModel):
    kind: str = Field(default=CODEX_REVIEW_COMPLETED_EVENT_KIND)
    run_id: str
    review_iteration: int
    has_actionable_findings: bool
    review_result_path: NonEmptyStr
    review_result_sha256: Sha256Hex

    @field_validator("kind")
    @classmethod
    def kind_is_codex_review_completed(cls, value: str) -> str:
        if value != CODEX_REVIEW_COMPLETED_EVENT_KIND:
            raise ValueError("kind must be codex_review_completed")
        return value


class CodexReviewBlockedEvent(DomainModel):
    kind: str = Field(default=CODEX_REVIEW_BLOCKED_EVENT_KIND)
    run_id: str
    block_reason_kind: NonEmptyStr
    block_reason_summary: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_codex_review_blocked(cls, value: str) -> str:
        if value != CODEX_REVIEW_BLOCKED_EVENT_KIND:
            raise ValueError("kind must be codex_review_blocked")
        return value


class CodexUsageCapacityDetectedEvent(DomainModel):
    kind: str = Field(default=CODEX_USAGE_CAPACITY_DETECTED_EVENT_KIND)
    run_id: str
    review_iteration: int
    evidence_source: Literal[
        "structured_error",
        "provider_message_limit",
        "post_failure_capacity_probe",
    ] = "structured_error"
    operational_failure_kind: NonEmptyStr | None = None
    preserved_failed_attempt_id: NonEmptyStr | None = None
    preserved_retry_generation: int | None = None
    routing_auto_retry_policy_version: NonEmptyStr | None = None
    routing_auto_retry_eligible: bool = False
    routing_auto_retry_authorizations_used: int = 0
    routing_auto_retry_due_at: NonEmptyStr | None = None
    routing_auto_retry_exhausted: bool = False
    routing_failure_post_probe_status: Literal["available", "exhausted", "unavailable"] | None = (
        None
    )
    routing_failure_post_probe_reason: NonEmptyStr | None = None
    capacity_role: Literal["implementer", "reviewer"] | None = None
    capacity_turn: Literal["initial", "correction"] | None = None

    @model_serializer(mode="wrap")
    def _serialize_capacity_event(
        self,
        handler: Callable[[CodexUsageCapacityDetectedEvent], dict[str, object]],
    ) -> dict[str, object]:
        data = handler(self)
        if self.capacity_role is None:
            data.pop("capacity_role", None)
        if self.capacity_turn is None:
            data.pop("capacity_turn", None)
        return data

    @field_validator("routing_auto_retry_authorizations_used", mode="before")
    @classmethod
    def reject_bool_routing_authorizations_capacity(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("routing_auto_retry_authorizations_used must be an integer")
        if isinstance(value, float):
            raise ValueError("routing_auto_retry_authorizations_used must be an integer")
        if isinstance(value, str):
            raise ValueError("routing_auto_retry_authorizations_used must be an integer")
        return value

    @field_validator("routing_failure_post_probe_reason")
    @classmethod
    def routing_probe_reason_capacity(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in ROUTING_FAILURE_POST_PROBE_REASONS:
            raise ValueError("routing_failure_post_probe_reason is not supported")
        return value

    @field_validator("routing_auto_retry_due_at")
    @classmethod
    def canonical_routing_due_at_capacity(cls, value: str | None) -> str | None:
        if value is None:
            return None
        canonical = encode_utc_instant(value)
        if value != canonical:
            raise ValueError("routing_auto_retry_due_at must use canonical UTC Z encoding")
        return value

    @field_validator("routing_auto_retry_policy_version")
    @classmethod
    def routing_policy_version_capacity(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value != ROUTING_AUTO_RETRY_POLICY_VERSION:
            raise ValueError("routing_auto_retry_policy_version is not supported")
        return value

    @field_validator("routing_auto_retry_eligible", "routing_auto_retry_exhausted", mode="before")
    @classmethod
    def strict_routing_bools_capacity(cls, value: object) -> object:
        if value is not None and not isinstance(value, bool):
            raise ValueError("routing retry boolean fields must be booleans")
        return value

    @model_validator(mode="after")
    def routing_capacity_event_consistent(self) -> CodexUsageCapacityDetectedEvent:
        if self.routing_auto_retry_authorizations_used < 0:
            raise ValueError("routing_auto_retry_authorizations_used must be >= 0")
        if self.routing_auto_retry_authorizations_used > ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS:
            raise ValueError("routing_auto_retry_authorizations_used exceeds policy limit")
        if self.routing_auto_retry_due_at and not self.routing_auto_retry_eligible:
            raise ValueError("routing_auto_retry_due_at requires routing_auto_retry_eligible")
        if self.routing_auto_retry_exhausted and self.routing_auto_retry_eligible:
            raise ValueError("routing_auto_retry_exhausted cannot be eligible")
        if self.routing_auto_retry_eligible:
            if self.operational_failure_kind != FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT:
                raise ValueError("routing eligibility requires routing failure kind")
            if self.routing_auto_retry_policy_version != ROUTING_AUTO_RETRY_POLICY_VERSION:
                raise ValueError("routing eligibility requires fixed policy version")
            if not self.routing_auto_retry_due_at:
                raise ValueError("routing eligibility requires due time")
            if self.routing_auto_retry_authorizations_used >= ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS:
                raise ValueError("routing_auto_retry_eligible requires remaining allowance")
        return self

    @field_validator("kind")
    @classmethod
    def kind_is_codex_usage_capacity_detected(cls, value: str) -> str:
        if value != CODEX_USAGE_CAPACITY_DETECTED_EVENT_KIND:
            raise ValueError("kind must be codex_usage_capacity_detected")
        return value


class CodexReviewRetryableFailureEvent(DomainModel):
    kind: str = Field(default=CODEX_REVIEW_RETRYABLE_FAILURE_EVENT_KIND)
    run_id: str
    review_iteration: int
    failure_kind: NonEmptyStr
    attempt_id: NonEmptyStr
    retry_generation: int
    routing_auto_retry_policy_version: NonEmptyStr | None = None
    routing_auto_retry_eligible: bool = False
    routing_auto_retry_authorizations_used: int = 0
    routing_auto_retry_due_at: NonEmptyStr | None = None
    routing_auto_retry_exhausted: bool = False
    routing_failure_post_probe_status: Literal["available", "exhausted", "unavailable"] | None = (
        None
    )
    routing_failure_post_probe_reason: NonEmptyStr | None = None

    @field_validator("routing_auto_retry_authorizations_used", mode="before")
    @classmethod
    def reject_bool_routing_authorizations_failure(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("routing_auto_retry_authorizations_used must be an integer")
        if isinstance(value, float):
            raise ValueError("routing_auto_retry_authorizations_used must be an integer")
        if isinstance(value, str):
            raise ValueError("routing_auto_retry_authorizations_used must be an integer")
        return value

    @field_validator("routing_failure_post_probe_reason")
    @classmethod
    def routing_probe_reason_failure(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in ROUTING_FAILURE_POST_PROBE_REASONS:
            raise ValueError("routing_failure_post_probe_reason is not supported")
        return value

    @field_validator("routing_auto_retry_due_at")
    @classmethod
    def canonical_routing_due_at_failure(cls, value: str | None) -> str | None:
        if value is None:
            return None
        canonical = encode_utc_instant(value)
        if value != canonical:
            raise ValueError("routing_auto_retry_due_at must use canonical UTC Z encoding")
        return value

    @field_validator("routing_auto_retry_policy_version")
    @classmethod
    def routing_policy_version_failure(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value != ROUTING_AUTO_RETRY_POLICY_VERSION:
            raise ValueError("routing_auto_retry_policy_version is not supported")
        return value

    @field_validator("routing_auto_retry_eligible", "routing_auto_retry_exhausted", mode="before")
    @classmethod
    def strict_routing_bools_failure(cls, value: object) -> object:
        if value is not None and not isinstance(value, bool):
            raise ValueError("routing retry boolean fields must be booleans")
        return value

    @model_validator(mode="after")
    def routing_retryable_failure_consistent(self) -> CodexReviewRetryableFailureEvent:
        if self.routing_auto_retry_authorizations_used < 0:
            raise ValueError("routing_auto_retry_authorizations_used must be >= 0")
        if self.routing_auto_retry_authorizations_used > ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS:
            raise ValueError("routing_auto_retry_authorizations_used exceeds policy limit")
        if self.routing_auto_retry_due_at and not self.routing_auto_retry_eligible:
            raise ValueError("routing_auto_retry_due_at requires routing_auto_retry_eligible")
        if self.routing_auto_retry_exhausted and self.routing_auto_retry_eligible:
            raise ValueError("routing_auto_retry_exhausted cannot be eligible")
        if self.routing_auto_retry_eligible:
            if self.failure_kind != FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT:
                raise ValueError("routing eligibility requires routing failure kind")
            if self.routing_auto_retry_policy_version != ROUTING_AUTO_RETRY_POLICY_VERSION:
                raise ValueError("routing eligibility requires fixed policy version")
            if not self.routing_auto_retry_due_at:
                raise ValueError("routing eligibility requires due time")
            if self.retry_generation < 1:
                raise ValueError("routing eligibility requires active retry generation")
            if self.routing_auto_retry_authorizations_used >= ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS:
                raise ValueError("routing_auto_retry_eligible requires remaining allowance")
        return self

    @field_validator("kind")
    @classmethod
    def kind_is_codex_review_retryable_failure(cls, value: str) -> str:
        if value != CODEX_REVIEW_RETRYABLE_FAILURE_EVENT_KIND:
            raise ValueError("kind must be codex_review_retryable_failure")
        return value


class CodexReviewRetryRequestedEvent(DomainModel):
    kind: str = Field(default=CODEX_REVIEW_RETRY_REQUESTED_EVENT_KIND)
    run_id: str
    review_iteration: int
    retry_generation: int
    idempotent_replay: bool
    authorization_source: Literal["manual", "automatic"] = "manual"

    @field_validator("kind")
    @classmethod
    def kind_is_codex_review_retry_requested(cls, value: str) -> str:
        if value != CODEX_REVIEW_RETRY_REQUESTED_EVENT_KIND:
            raise ValueError("kind must be codex_review_retry_requested")
        return value


class CodexReviewRecoverySuccessorCreatedEvent(DomainModel):
    kind: str = Field(default=CODEX_REVIEW_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND)
    source_run_id: str
    successor_run_id: str
    recovery_key: NonEmptyStr
    review_iteration: int

    @field_validator("kind")
    @classmethod
    def kind_is_codex_review_recovery_successor_created(cls, value: str) -> str:
        if value != CODEX_REVIEW_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND:
            raise ValueError("kind must be codex_review_recovery_successor_created")
        return value


class CodexCapacityAvailableEvent(DomainModel):
    kind: str = Field(default=CODEX_CAPACITY_AVAILABLE_EVENT_KIND)
    run_id: str
    review_iteration: int
    capacity_role: Literal["implementer", "reviewer"] | None = None

    @model_serializer(mode="wrap")
    def _serialize_capacity_available(
        self,
        handler: Callable[[CodexCapacityAvailableEvent], dict[str, object]],
    ) -> dict[str, object]:
        data = handler(self)
        if self.capacity_role is None:
            data.pop("capacity_role", None)
        return data

    @field_validator("kind")
    @classmethod
    def kind_is_codex_capacity_available(cls, value: str) -> str:
        if value != CODEX_CAPACITY_AVAILABLE_EVENT_KIND:
            raise ValueError("kind must be codex_capacity_available")
        return value


class CodexCapacityRetryAuthorizedEvent(DomainModel):
    kind: str = Field(default=CODEX_CAPACITY_RETRY_AUTHORIZED_EVENT_KIND)
    run_id: str
    review_iteration: int
    capacity_wait_generation: int
    idempotent_replay: bool

    @field_validator("kind")
    @classmethod
    def kind_is_codex_capacity_retry_authorized(cls, value: str) -> str:
        if value != CODEX_CAPACITY_RETRY_AUTHORIZED_EVENT_KIND:
            raise ValueError("kind must be codex_capacity_retry_authorized")
        return value


class WaitingForCursorFixEnteredEvent(DomainModel):
    kind: str = Field(default=WAITING_FOR_CURSOR_FIX_EVENT_KIND)
    run_id: str
    review_iteration: int
    review_result_path: NonEmptyStr
    review_result_sha256: Sha256Hex
    fix_prompt_path: NonEmptyStr
    fix_prompt_sha256: Sha256Hex
    correction_envelope_path: NonEmptyStr
    correction_envelope_sha256: Sha256Hex

    @field_validator("kind")
    @classmethod
    def kind_is_waiting_for_cursor_fix_entered(cls, value: str) -> str:
        if value != WAITING_FOR_CURSOR_FIX_EVENT_KIND:
            raise ValueError("kind must be waiting_for_cursor_fix_entered")
        return value


class RunCompletedEvent(DomainModel):
    kind: str = Field(default=RUN_COMPLETED_EVENT_KIND)
    run_id: str
    review_iteration: int

    @field_validator("kind")
    @classmethod
    def kind_is_run_completed(cls, value: str) -> str:
        if value != RUN_COMPLETED_EVENT_KIND:
            raise ValueError("kind must be run_completed")
        return value


class RunCompletedWithResidualRiskEvent(DomainModel):
    kind: str = Field(default=RUN_COMPLETED_WITH_RESIDUAL_RISK_EVENT_KIND)
    run_id: str
    review_iteration: int

    @field_validator("kind")
    @classmethod
    def kind_is_run_completed_with_residual_risk(cls, value: str) -> str:
        if value != RUN_COMPLETED_WITH_RESIDUAL_RISK_EVENT_KIND:
            raise ValueError("kind must be run_completed_with_residual_risk")
        return value


class SequenceCheckpointRequestedEvent(DomainModel):
    kind: str = Field(default=SEQUENCE_CHECKPOINT_REQUESTED_EVENT_KIND)
    run_id: str
    sequence_id: NonEmptyStr
    accepted_outcome: Literal["completed", "completed_with_residual_risk"]
    review_iteration: int
    checkpoint_intent_artifact_path: NonEmptyStr
    checkpoint_intent_sha256: Sha256Hex
    checkpoint_trusted_tree_sha256: Sha256Hex

    @field_validator("kind")
    @classmethod
    def kind_is_sequence_checkpoint_requested(cls, value: str) -> str:
        if value != SEQUENCE_CHECKPOINT_REQUESTED_EVENT_KIND:
            raise ValueError("kind must be sequence_checkpoint_requested")
        return value


class SequenceCheckpointCommittedEvent(DomainModel):
    kind: str = Field(default=SEQUENCE_CHECKPOINT_COMMITTED_EVENT_KIND)
    run_id: str
    sequence_id: NonEmptyStr
    commit_sha256_prefix: NonEmptyStr
    tree_sha256_prefix: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_sequence_checkpoint_committed(cls, value: str) -> str:
        if value != SEQUENCE_CHECKPOINT_COMMITTED_EVENT_KIND:
            raise ValueError("kind must be sequence_checkpoint_committed")
        return value


class SequenceHandoffCompletedEvent(DomainModel):
    kind: str = Field(default=SEQUENCE_HANDOFF_COMPLETED_EVENT_KIND)
    predecessor_run_id: str
    successor_run_id: str
    sequence_id: NonEmptyStr
    predecessor_ordinal: int
    successor_ordinal: int

    @field_validator("kind")
    @classmethod
    def kind_is_sequence_handoff_completed(cls, value: str) -> str:
        if value != SEQUENCE_HANDOFF_COMPLETED_EVENT_KIND:
            raise ValueError("kind must be sequence_handoff_completed")
        return value


class SequenceFinalizedEvent(DomainModel):
    kind: str = Field(default=SEQUENCE_FINALIZED_EVENT_KIND)
    sequence_id: NonEmptyStr
    final_run_id: str
    final_outcome: Literal["completed", "completed_with_residual_risk"]

    @field_validator("kind")
    @classmethod
    def kind_is_sequence_finalized(cls, value: str) -> str:
        if value != SEQUENCE_FINALIZED_EVENT_KIND:
            raise ValueError("kind must be sequence_finalized")
        return value


class SequenceAbortRequestedEvent(DomainModel):
    kind: str = Field(default=SEQUENCE_ABORT_REQUESTED_EVENT_KIND)
    sequence_id: NonEmptyStr
    reason: NonEmptyStr = "user_requested_abort"
    current_run_id: str | None = None

    @field_validator("kind")
    @classmethod
    def kind_is_sequence_abort_requested(cls, value: str) -> str:
        if value != SEQUENCE_ABORT_REQUESTED_EVENT_KIND:
            raise ValueError("kind must be sequence_abort_requested")
        return value


class SequenceAbortedEvent(DomainModel):
    kind: str = Field(default=SEQUENCE_ABORTED_EVENT_KIND)
    sequence_id: NonEmptyStr
    reason: NonEmptyStr
    current_run_id: str | None = None
    cancelled_ordinal_count: int = 0

    @field_validator("kind")
    @classmethod
    def kind_is_sequence_aborted(cls, value: str) -> str:
        if value != SEQUENCE_ABORTED_EVENT_KIND:
            raise ValueError("kind must be sequence_aborted")
        return value


class SequenceBlockedEvent(DomainModel):
    kind: str = Field(default=SEQUENCE_BLOCKED_EVENT_KIND)
    sequence_id: NonEmptyStr
    current_run_id: str
    block_reason_kind: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_sequence_blocked(cls, value: str) -> str:
        if value != SEQUENCE_BLOCKED_EVENT_KIND:
            raise ValueError("kind must be sequence_blocked")
        return value


class MaxIterationsReachedEvent(DomainModel):
    kind: str = Field(default=MAX_ITERATIONS_REACHED_EVENT_KIND)
    run_id: str
    review_iteration: int
    review_result_path: NonEmptyStr | None = None
    review_result_sha256: Sha256Hex | None = None
    fix_prompt_path: NonEmptyStr | None = None
    fix_prompt_sha256: Sha256Hex | None = None
    correction_envelope_path: NonEmptyStr | None = None
    correction_envelope_sha256: Sha256Hex | None = None

    @field_validator("kind")
    @classmethod
    def kind_is_max_iterations_reached(cls, value: str) -> str:
        if value != MAX_ITERATIONS_REACHED_EVENT_KIND:
            raise ValueError("kind must be max_iterations_reached")
        return value


class ReviewBudgetExtendedEvent(DomainModel):
    kind: str = Field(default=REVIEW_BUDGET_EXTENDED_EVENT_KIND)
    run_id: str
    review_iteration: int
    previous_effective_total: int
    new_effective_total: int
    review_result_path: NonEmptyStr
    review_result_sha256: Sha256Hex
    fix_prompt_path: NonEmptyStr
    fix_prompt_sha256: Sha256Hex
    correction_envelope_path: NonEmptyStr
    correction_envelope_sha256: Sha256Hex

    @field_validator("kind")
    @classmethod
    def kind_is_review_budget_extended(cls, value: str) -> str:
        if value != REVIEW_BUDGET_EXTENDED_EVENT_KIND:
            raise ValueError("kind must be review_budget_extended")
        return value

    @field_validator("previous_effective_total", "new_effective_total", "review_iteration")
    @classmethod
    def positive_integers(cls, value: int) -> int:
        if value < 1:
            raise ValueError("review budget extension totals must be positive")
        return value


class AbortRequestedEvent(DomainModel):
    kind: str = Field(default=ABORT_REQUESTED_EVENT_KIND)
    run_id: str
    reason: NonEmptyStr = "user_requested_abort"

    @field_validator("kind")
    @classmethod
    def kind_is_abort_requested(cls, value: str) -> str:
        if value != ABORT_REQUESTED_EVENT_KIND:
            raise ValueError("kind must be abort_requested")
        return value


class RunAbortedEvent(DomainModel):
    kind: str = Field(default=RUN_ABORTED_EVENT_KIND)
    run_id: str
    reason: NonEmptyStr
    prior_state_kind: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_run_aborted(cls, value: str) -> str:
        if value != RUN_ABORTED_EVENT_KIND:
            raise ValueError("kind must be run_aborted")
        return value


class AttemptResultStaleEvent(DomainModel):
    kind: str = Field(default=ATTEMPT_RESULT_STALE_EVENT_KIND)
    run_id: str
    attempt_id: str
    rejection_kind: NonEmptyStr
    safe_summary: NonEmptyStr

    @field_validator("kind")
    @classmethod
    def kind_is_attempt_result_stale(cls, value: str) -> str:
        if value != ATTEMPT_RESULT_STALE_EVENT_KIND:
            raise ValueError("kind must be attempt_result_stale")
        return value


def _scheduler_event_discriminator(value: object) -> str:
    if isinstance(value, dict):
        kind = value.get("kind")
        if isinstance(kind, str):
            return kind
    kind = getattr(value, "kind", None)
    if isinstance(kind, str):
        return kind
    raise ValueError("scheduler event payload must include kind")


SchedulerEvent = Annotated[
    Annotated[CursorTimeoutRetryEvent, Tag("cursor_timeout_retry")]
    | Annotated[
        CursorSdkNoProgressAuthorizedEvent,
        Tag("cursor_sdk_no_progress_authorized"),
    ]
    | Annotated[
        CodexImplementerTimeoutRetryEvent,
        Tag("codex_implementer_timeout_retry"),
    ]
    | Annotated[RunSubmittedEvent, Tag(SUBMITTED_EVENT_KIND)]
    | Annotated[RunAuthorizedEvent, Tag(AUTHORIZED_EVENT_KIND)]
    | Annotated[WorktreeAdmittedEvent, Tag(ADMISSION_EVENT_KIND)]
    | Annotated[WorktreeAdmissionBlockedEvent, Tag(ADMISSION_BLOCKED_EVENT_KIND)]
    | Annotated[TimerFiredEvent, Tag(TIMER_FIRED_EVENT_KIND)]
    | Annotated[SyntheticEffectCompletedEvent, Tag(SYNTHETIC_EFFECT_COMPLETED_EVENT_KIND)]
    | Annotated[AttemptLaunchRequestedEvent, Tag(ATTEMPT_LAUNCH_REQUESTED_EVENT_KIND)]
    | Annotated[AttemptCompletedEvent, Tag(ATTEMPT_COMPLETED_EVENT_KIND)]
    | Annotated[AttemptUncertainEvent, Tag(ATTEMPT_UNCERTAIN_EVENT_KIND)]
    | Annotated[TickStaleRejectedEvent, Tag(TICK_STALE_REJECTED_EVENT_KIND)]
    | Annotated[PreflightCompletedEvent, Tag(PREFLIGHT_COMPLETED_EVENT_KIND)]
    | Annotated[PreflightBlockedEvent, Tag(PREFLIGHT_BLOCKED_EVENT_KIND)]
    | Annotated[
        ImplementerDispatchBlockedEvent,
        Tag(IMPLEMENTER_DISPATCH_BLOCKED_EVENT_KIND),
    ]
    | Annotated[CursorChatCreatedEvent, Tag(CURSOR_CHAT_CREATED_EVENT_KIND)]
    | Annotated[
        CursorInitialRecoverySuccessorCreatedEvent,
        Tag(CURSOR_INITIAL_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND),
    ]
    | Annotated[
        CodexImplementerRecoverySuccessorCreatedEvent,
        Tag(CODEX_IMPLEMENTER_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND),
    ]
    | Annotated[CursorChatBlockedEvent, Tag(CURSOR_CHAT_BLOCKED_EVENT_KIND)]
    | Annotated[CursorTurnCompletedEvent, Tag(CURSOR_TURN_COMPLETED_EVENT_KIND)]
    | Annotated[CursorSdkAgentCreatedEvent, Tag(CURSOR_SDK_AGENT_CREATED_EVENT_KIND)]
    | Annotated[CursorSdkTurnCompletedEvent, Tag(CURSOR_SDK_TURN_COMPLETED_EVENT_KIND)]
    | Annotated[
        CursorSdkReconciliationRequestedEvent,
        Tag(CURSOR_SDK_RECONCILIATION_REQUESTED_EVENT_KIND),
    ]
    | Annotated[CursorSdkReconciledEvent, Tag(CURSOR_SDK_RECONCILED_EVENT_KIND)]
    | Annotated[CursorSdkReconciledEventV2, Tag(CURSOR_SDK_RECONCILED_V2_EVENT_KIND)]
    | Annotated[CursorTurnBlockedEvent, Tag(CURSOR_TURN_BLOCKED_EVENT_KIND)]
    | Annotated[CursorUsageLimitDetectedEvent, Tag(CURSOR_USAGE_LIMIT_DETECTED_EVENT_KIND)]
    | Annotated[StagingCompletedEvent, Tag(STAGING_COMPLETED_EVENT_KIND)]
    | Annotated[StagingBlockedEvent, Tag(STAGING_BLOCKED_EVENT_KIND)]
    | Annotated[AwaitingCodexReviewEnteredEvent, Tag(AWAITING_CODEX_REVIEW_EVENT_KIND)]
    | Annotated[CodexReviewerBoundEvent, Tag(CODEX_REVIEWER_BOUND_EVENT_KIND)]
    | Annotated[
        CodexImplementerTurnCompletedEvent,
        Tag(CODEX_IMPLEMENTER_TURN_COMPLETED_EVENT_KIND),
    ]
    | Annotated[CodexImplementerBlockedEvent, Tag(CODEX_IMPLEMENTER_BLOCKED_EVENT_KIND)]
    | Annotated[CodexBootstrapUncertainEvent, Tag(CODEX_BOOTSTRAP_UNCERTAIN_EVENT_KIND)]
    | Annotated[CodexReviewScheduledEvent, Tag(CODEX_REVIEW_SCHEDULED_EVENT_KIND)]
    | Annotated[CodexReviewCompletedEvent, Tag(CODEX_REVIEW_COMPLETED_EVENT_KIND)]
    | Annotated[CodexReviewBlockedEvent, Tag(CODEX_REVIEW_BLOCKED_EVENT_KIND)]
    | Annotated[CodexUsageCapacityDetectedEvent, Tag(CODEX_USAGE_CAPACITY_DETECTED_EVENT_KIND)]
    | Annotated[CodexCapacityAvailableEvent, Tag(CODEX_CAPACITY_AVAILABLE_EVENT_KIND)]
    | Annotated[CodexCapacityRetryAuthorizedEvent, Tag(CODEX_CAPACITY_RETRY_AUTHORIZED_EVENT_KIND)]
    | Annotated[CodexReviewRetryableFailureEvent, Tag(CODEX_REVIEW_RETRYABLE_FAILURE_EVENT_KIND)]
    | Annotated[CodexReviewRetryRequestedEvent, Tag(CODEX_REVIEW_RETRY_REQUESTED_EVENT_KIND)]
    | Annotated[
        CodexReviewRecoverySuccessorCreatedEvent,
        Tag(CODEX_REVIEW_RECOVERY_SUCCESSOR_CREATED_EVENT_KIND),
    ]
    | Annotated[WaitingForCursorFixEnteredEvent, Tag(WAITING_FOR_CURSOR_FIX_EVENT_KIND)]
    | Annotated[RunCompletedEvent, Tag(RUN_COMPLETED_EVENT_KIND)]
    | Annotated[RunCompletedWithResidualRiskEvent, Tag(RUN_COMPLETED_WITH_RESIDUAL_RISK_EVENT_KIND)]
    | Annotated[SequenceCheckpointRequestedEvent, Tag(SEQUENCE_CHECKPOINT_REQUESTED_EVENT_KIND)]
    | Annotated[SequenceCheckpointCommittedEvent, Tag(SEQUENCE_CHECKPOINT_COMMITTED_EVENT_KIND)]
    | Annotated[SequenceHandoffCompletedEvent, Tag(SEQUENCE_HANDOFF_COMPLETED_EVENT_KIND)]
    | Annotated[SequenceFinalizedEvent, Tag(SEQUENCE_FINALIZED_EVENT_KIND)]
    | Annotated[SequenceAbortRequestedEvent, Tag(SEQUENCE_ABORT_REQUESTED_EVENT_KIND)]
    | Annotated[SequenceAbortedEvent, Tag(SEQUENCE_ABORTED_EVENT_KIND)]
    | Annotated[SequenceBlockedEvent, Tag(SEQUENCE_BLOCKED_EVENT_KIND)]
    | Annotated[MaxIterationsReachedEvent, Tag(MAX_ITERATIONS_REACHED_EVENT_KIND)]
    | Annotated[ReviewBudgetExtendedEvent, Tag(REVIEW_BUDGET_EXTENDED_EVENT_KIND)]
    | Annotated[AbortRequestedEvent, Tag(ABORT_REQUESTED_EVENT_KIND)]
    | Annotated[RunAbortedEvent, Tag(RUN_ABORTED_EVENT_KIND)]
    | Annotated[AttemptResultStaleEvent, Tag(ATTEMPT_RESULT_STALE_EVENT_KIND)],
    Discriminator(_scheduler_event_discriminator),
]

SCHEDULER_EVENT_ADAPTER: TypeAdapter[SchedulerEvent] = TypeAdapter(SchedulerEvent)


def parse_scheduler_event(payload: object) -> SchedulerEvent:
    return SCHEDULER_EVENT_ADAPTER.validate_python(payload)
