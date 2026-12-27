"""Scheduler run state models for the central ledger."""

from __future__ import annotations

import re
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

from ai_dev_loop.config import (
    CODEX_IMPLEMENTER_APPROVAL_POLICY,
    CODEX_IMPLEMENTER_SANDBOX,
    CODEX_REVIEW_REASONING_EFFORTS,
    CursorSdkSelection,
)
from ai_dev_loop.scheduler.domain.codex_contract import (
    CODEX_IMPLEMENTER_RESERVATION_HOLD_BLOCK_KINDS,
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
from ai_dev_loop.scheduler.domain.implementer import (
    assert_distinct_implementer_and_reviewer_sessions,
)

SUBMITTED_STATE_SCHEMA_VERSION = 1
SCHEDULER_STATE_SCHEMA_VERSION = 2
SCHEDULER_STATE_SCHEMA_VERSION_V4 = 4
SUBMITTED_CONTEXT_SCHEMA_VERSION = 1
SUBMITTED_CONTEXT_SCHEMA_VERSION_FRESH = 2
SUBMITTED_CONTEXT_SCHEMA_VERSION_AGENT_LED = 3
SUBMITTED_CONTEXT_SCHEMA_VERSION_SEQUENCE = 4
SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER = 5
SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER_SEQUENCE = 6
SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK = 7
SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SEQUENCE = 8
SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE = 9
SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE_SEQUENCE = 10

CURSOR_SDK_TOOL_POLICY = "scheduler-owned-no-shell"
_CURSOR_SDK_AGENT_ID = re.compile(
    r"^(?:agent-)?[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-"
    r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)
_CURSOR_SDK_RUN_ID = re.compile(
    r"^run-[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-5][0-9a-fA-F]{3}-"
    r"[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$"
)


class RepositoryTargetBinding(DomainModel):
    root: NonEmptyStr
    worktree_key: Sha256Hex


class RepositoryBinding(DomainModel):
    root: NonEmptyStr
    git_common_dir: NonEmptyStr
    git_dir: NonEmptyStr
    branch: NonEmptyStr
    initial_head: NonEmptyStr
    worktree_key: Sha256Hex


class PlanPromptBinding(DomainModel):
    plan_repository_path: NonEmptyStr
    prompt_source_repository_path: NonEmptyStr
    plan_artifact_path: NonEmptyStr
    plan_sha256: Sha256Hex
    prompt_artifact_path: NonEmptyStr
    prompt_sha256: Sha256Hex


class EffectiveConfigBinding(DomainModel):
    effective_config_artifact_path: NonEmptyStr
    effective_config_sha256: Sha256Hex
    source_config_artifact_path: NonEmptyStr
    source_config_sha256: Sha256Hex


class FreshCodexReviewerBinding(DomainModel):
    review_model: NonEmptyStr
    review_reasoning_effort: NonEmptyStr
    review_model_source: Literal["explicit"]
    review_reasoning_source: Literal["explicit"]
    command: NonEmptyStr
    review_skill: NonEmptyStr
    sandbox: NonEmptyStr
    binding_artifact_path: NonEmptyStr
    binding_sha256: Sha256Hex


class CodexRuntimeBinding(DomainModel):
    session_id: UuidSessionId
    session_model: NonEmptyStr
    session_reasoning_effort: NonEmptyStr
    review_model: NonEmptyStr
    review_reasoning_effort: NonEmptyStr
    review_model_source: Literal["session", "explicit"]
    review_reasoning_source: Literal["session", "explicit"]
    model_family_warning: str | None
    session_origin: NonEmptyStr
    source_event_type: NonEmptyStr
    source_timestamp: str | None
    command: NonEmptyStr
    review_skill: NonEmptyStr
    sandbox: NonEmptyStr
    session_runtime_artifact_path: NonEmptyStr
    session_runtime_sha256: Sha256Hex


class CursorBinding(DomainModel):
    command: NonEmptyStr
    model: NonEmptyStr
    output_format: NonEmptyStr
    force: bool
    trust_workspace: bool
    sandbox: NonEmptyStr


class CursorSdkBinding(DomainModel):
    """Complete immutable SDK selection for one submitted implementation."""

    schema_version: Literal[1, 2] = 1
    runtime: Literal["sdk-local"] = "sdk-local"
    sdk_version: CursorSdkSelection
    model: NonEmptyStr
    parameters: dict[str, str | bool]
    credential_ref: NonEmptyStr
    setting_sources: tuple[NonEmptyStr, ...]
    sandbox: Literal["enabled", "disabled"]
    tool_policy: Literal["scheduler-owned-no-shell"] = "scheduler-owned-no-shell"
    store_backend: Literal["sqlite"] | None = None
    native_store_layout_version: Literal[1] | None = None

    @field_validator("parameters", mode="before")
    @classmethod
    def canonical_parameters(cls, value: object) -> object:
        if not isinstance(value, dict) or not value:
            raise ValueError("SDK parameters must be a non-empty mapping")
        return {key: value[key] for key in sorted(value)}

    @model_validator(mode="after")
    def storage_matches_version(self) -> CursorSdkBinding:
        if self.schema_version == 1:
            if self.sdk_version != "1.0.37":
                raise ValueError("historical SDK binding requires its original version")
            if self.store_backend is not None or self.native_store_layout_version is not None:
                raise ValueError("historical SDK binding must not include storage fields")
        elif self.store_backend != "sqlite" or self.native_store_layout_version != 1:
            raise ValueError("SDK binding v2 requires SQLite native layout v1")
        return self

    @model_serializer(mode="wrap")
    def _serialize_sdk_binding(
        self, handler: Callable[[CursorSdkBinding], dict[str, object]]
    ) -> dict[str, object]:
        data = handler(self)
        if self.schema_version == 1:
            data.pop("store_backend", None)
            data.pop("native_store_layout_version", None)
        return data


class WorkflowLimits(DomainModel):
    max_review_iterations: int
    stage_mode: NonEmptyStr
    cursor_timeout_minutes: int
    codex_timeout_minutes: int
    require_clean_worktree: bool

    @field_validator("max_review_iterations", "cursor_timeout_minutes", "codex_timeout_minutes")
    @classmethod
    def positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("must be >= 1")
        return value


class ControllerBinding(DomainModel):
    controller_session_id: UuidSessionId | None = None


class SequenceRunBinding(DomainModel):
    sequence_id: NonEmptyStr
    ordinal: int
    total_phases: int
    entry_hash: Sha256Hex

    @field_validator("ordinal", "total_phases")
    @classmethod
    def positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("must be >= 1")
        return value

    @model_validator(mode="after")
    def ordinal_within_total(self) -> SequenceRunBinding:
        if self.ordinal > self.total_phases:
            raise ValueError("ordinal must be <= total_phases")
        return self


class ImplementerBinding(DomainModel):
    """Frozen implementer selection, independent of reviewer B.

    ``session_id`` stays absent until an authenticated execution capture. The
    durable ``purpose`` is always ``implementer`` and is never inferred.
    """

    schema_version: Literal[1, 2] = 1
    provider: Literal["cursor", "codex"]
    purpose: Literal["implementer"] = "implementer"
    runtime: Literal["sdk-local"] | None = None
    command: NonEmptyStr | None = None
    model: NonEmptyStr
    reasoning_effort: NonEmptyStr | None = None
    timeout_minutes: int
    sandbox: NonEmptyStr
    approval_policy: Literal["never"] | None = None
    session_id: UuidSessionId | None = None

    @field_validator("timeout_minutes", mode="before")
    @classmethod
    def reject_bool_timeout(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("timeout_minutes must be a positive integer")
        return value

    @field_validator("timeout_minutes")
    @classmethod
    def timeout_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("timeout_minutes must be >= 1")
        return value

    @model_validator(mode="after")
    def provider_settings(self) -> ImplementerBinding:
        if self.schema_version == 2:
            if self.provider != "cursor" or self.runtime != "sdk-local":
                raise ValueError("implementer schema v2 requires Cursor SDK runtime")
            if self.command is not None:
                raise ValueError("Cursor SDK implementer must not freeze a CLI command")
            if self.reasoning_effort is not None or self.approval_policy is not None:
                raise ValueError("Cursor SDK implementer must not include Codex settings")
            return self
        if self.runtime is not None:
            raise ValueError("historical implementer binding must not include runtime")
        if self.command is None:
            raise ValueError("historical implementer binding requires command")
        if self.provider == "cursor":
            if self.reasoning_effort is not None or self.approval_policy is not None:
                raise ValueError(
                    "cursor implementer must not include Codex reasoning or approval policy"
                )
            return self
        if self.reasoning_effort is None:
            raise ValueError("codex implementer requires reasoning_effort")
        if self.reasoning_effort not in CODEX_REVIEW_REASONING_EFFORTS:
            raise ValueError("codex implementer reasoning_effort is not supported")
        if self.sandbox != CODEX_IMPLEMENTER_SANDBOX:
            raise ValueError("codex implementer sandbox must be workspace-write")
        if self.approval_policy != CODEX_IMPLEMENTER_APPROVAL_POLICY:
            raise ValueError(
                "codex implementer approval policy must be the explicit noninteractive policy"
            )
        return self

    @model_serializer(mode="wrap")
    def _serialize_implementer(
        self,
        handler: Callable[[ImplementerBinding], dict[str, object]],
    ) -> dict[str, object]:
        data = handler(self)
        if self.schema_version == 1:
            data.pop("runtime", None)
        else:
            data.pop("command", None)
        return data


class SubmittedRunContext(DomainModel):
    """Frozen immutable input context for a submitted scheduler run."""

    schema_version: int = Field(default=SUBMITTED_CONTEXT_SCHEMA_VERSION_AGENT_LED)
    project_name: NonEmptyStr
    repository: RepositoryBinding | RepositoryTargetBinding
    plan_prompt: PlanPromptBinding
    effective_config: EffectiveConfigBinding
    codex: CodexRuntimeBinding | FreshCodexReviewerBinding
    cursor: CursorBinding | CursorSdkBinding
    workflow: WorkflowLimits
    controller: ControllerBinding
    sequence: SequenceRunBinding | None = None
    implementer: ImplementerBinding | None = None
    baseline_status_artifact_path: NonEmptyStr | None = None
    baseline_status_sha256: Sha256Hex | None = None

    @field_validator("schema_version")
    @classmethod
    def schema_version_supported(cls, value: int) -> int:
        if value not in {
            SUBMITTED_CONTEXT_SCHEMA_VERSION,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_FRESH,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_AGENT_LED,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE_SEQUENCE,
        }:
            raise ValueError("schema_version must be between 1 and 10")
        return value

    @model_validator(mode="after")
    def codex_binding_matches_schema(self) -> SubmittedRunContext:
        if (
            self.schema_version <= SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER_SEQUENCE
            and not isinstance(self.cursor, CursorBinding)
        ):
            raise ValueError("historical submitted contexts require CursorBinding")
        if (
            self.schema_version
            not in {
                SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER,
                SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER_SEQUENCE,
                SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK,
                SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SEQUENCE,
                SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE,
                SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE_SEQUENCE,
            }
            and self.implementer is not None
        ):
            raise ValueError("historical submitted contexts must not include implementer metadata")
        reviewer_session = getattr(self.codex, "session_id", None)
        implementer_session = None if self.implementer is None else self.implementer.session_id
        assert_distinct_implementer_and_reviewer_sessions(
            implementer_session if isinstance(implementer_session, str) else None,
            reviewer_session if isinstance(reviewer_session, str) else None,
        )
        if self.schema_version == SUBMITTED_CONTEXT_SCHEMA_VERSION:
            if not isinstance(self.codex, CodexRuntimeBinding):
                raise ValueError("schema_version 1 requires CodexRuntimeBinding")
            if not isinstance(self.repository, RepositoryBinding):
                raise ValueError("schema_version 1 requires RepositoryBinding")
            if self.baseline_status_artifact_path is None or self.baseline_status_sha256 is None:
                raise ValueError("schema_version 1 requires baseline fields")
        elif self.schema_version == SUBMITTED_CONTEXT_SCHEMA_VERSION_FRESH:
            if not isinstance(self.codex, FreshCodexReviewerBinding):
                raise ValueError("schema_version 2 requires FreshCodexReviewerBinding")
            if not isinstance(self.repository, RepositoryBinding):
                raise ValueError("schema_version 2 requires RepositoryBinding")
            if self.baseline_status_artifact_path is None or self.baseline_status_sha256 is None:
                raise ValueError("schema_version 2 requires baseline fields")
        elif self.schema_version == SUBMITTED_CONTEXT_SCHEMA_VERSION_AGENT_LED:
            if not isinstance(self.codex, FreshCodexReviewerBinding):
                raise ValueError("schema_version 3 requires FreshCodexReviewerBinding")
            if not isinstance(self.repository, RepositoryTargetBinding):
                raise ValueError("schema_version 3 requires RepositoryTargetBinding")
            if (
                self.baseline_status_artifact_path is not None
                or self.baseline_status_sha256 is not None
            ):
                raise ValueError("schema_version 3 must not include baseline fields")
            if self.sequence is not None:
                raise ValueError("schema_version 3 must not include sequence binding")
        elif self.schema_version == SUBMITTED_CONTEXT_SCHEMA_VERSION_SEQUENCE:
            if not isinstance(self.codex, FreshCodexReviewerBinding):
                raise ValueError("schema_version 4 requires FreshCodexReviewerBinding")
            if not isinstance(self.repository, RepositoryTargetBinding):
                raise ValueError("schema_version 4 requires RepositoryTargetBinding")
            if (
                self.baseline_status_artifact_path is not None
                or self.baseline_status_sha256 is not None
            ):
                raise ValueError("schema_version 4 must not include baseline fields")
            if self.sequence is None:
                raise ValueError("schema_version 4 requires sequence binding")
        elif self.schema_version in {
            SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER_SEQUENCE,
        }:
            if not isinstance(self.codex, FreshCodexReviewerBinding):
                raise ValueError("schema_version 5 requires FreshCodexReviewerBinding")
            if not isinstance(self.repository, RepositoryTargetBinding):
                raise ValueError("schema_version 5 requires RepositoryTargetBinding")
            if (
                self.baseline_status_artifact_path is not None
                or self.baseline_status_sha256 is not None
            ):
                raise ValueError("schema_version 5 must not include baseline fields")
            if (self.schema_version == SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER_SEQUENCE) != (
                self.sequence is not None
            ):
                raise ValueError("schema_version 6 requires sequence; version 5 must omit it")
            if self.implementer is None:
                raise ValueError("schema_version 5 requires implementer binding")
            if not isinstance(self.cursor, CursorBinding):
                raise ValueError("schema versions 5 and 6 require Cursor CLI binding")
        elif self.schema_version in {
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE_SEQUENCE,
        }:
            if not isinstance(self.codex, FreshCodexReviewerBinding):
                raise ValueError("Cursor SDK contexts require a fresh Codex reviewer")
            if not isinstance(self.repository, RepositoryTargetBinding):
                raise ValueError("Cursor SDK contexts require a repository target")
            if not isinstance(self.cursor, CursorSdkBinding):
                raise ValueError("Cursor SDK contexts require the complete SDK binding")
            if (
                self.baseline_status_artifact_path is not None
                or self.baseline_status_sha256 is not None
            ):
                raise ValueError("Cursor SDK contexts must not include baseline fields")
            if self.implementer is None:
                raise ValueError("Cursor SDK contexts require implementer metadata")
            if self.schema_version in {
                SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK,
                SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE,
            } and (self.implementer.provider != "cursor" or self.implementer.schema_version != 2):
                raise ValueError("standalone Cursor SDK context requires SDK implementer binding")
            if self.implementer.provider == "cursor" and self.implementer.schema_version != 2:
                raise ValueError("Cursor SDK implementer requires implementer schema v2")
            sequence_schema = self.schema_version in {
                SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SEQUENCE,
                SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE_SEQUENCE,
            }
            if sequence_schema != (self.sequence is not None):
                raise ValueError("Cursor SDK sequence context requires sequence binding")
            expected_binding_version = 2 if self.schema_version >= 9 else 1
            if self.cursor.schema_version != expected_binding_version:
                raise ValueError("Cursor SDK binding version disagrees with context schema")
        return self

    @model_serializer(mode="wrap")
    def _serialize_submitted_context(
        self,
        handler: Callable[[SubmittedRunContext], dict[str, object]],
    ) -> dict[str, object]:
        data = handler(self)
        if self.schema_version in {
            SUBMITTED_CONTEXT_SCHEMA_VERSION_AGENT_LED,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE_SEQUENCE,
        }:
            data.pop("baseline_status_artifact_path", None)
            data.pop("baseline_status_sha256", None)
        if self.schema_version not in {
            SUBMITTED_CONTEXT_SCHEMA_VERSION_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE_SEQUENCE,
        }:
            data.pop("sequence", None)
        if self.schema_version not in {
            SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_IMPLEMENTER_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SEQUENCE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE,
            SUBMITTED_CONTEXT_SCHEMA_VERSION_CURSOR_SDK_SQLITE_SEQUENCE,
        }:
            data.pop("implementer", None)
        return data


class SchedulerRunBase(DomainModel):
    """Shared scheduler run fields across lifecycle states."""

    run_id: NonEmptyStr
    version: int
    submitted_at: NonEmptyStr
    updated_at: NonEmptyStr
    idempotency_key: Sha256Hex
    context: SubmittedRunContext

    @field_validator("version")
    @classmethod
    def version_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("version must be >= 1")
        return value


class SubmittedState(SchedulerRunBase):
    """Queued scheduler run with a verified frozen context."""

    kind: Literal["queued"] = "queued"
    schema_version: int = Field(default=SUBMITTED_STATE_SCHEMA_VERSION)

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_one(cls, value: int) -> int:
        if value != 1:
            raise ValueError("schema_version must be 1")
        return value


class AuthorizedState(SchedulerRunBase):
    """Run explicitly authorized by controller A; awaiting first tick admission."""

    kind: Literal["authorized"] = "authorized"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION)
    authorized_at: NonEmptyStr
    authorized_controller_session_id: UuidSessionId | None = None

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_two(cls, value: int) -> int:
        if value != 2:
            raise ValueError("schema_version must be 2")
        return value


class AdmittedState(SchedulerRunBase):
    """Run that passed one-time Git worktree admission."""

    kind: Literal["admitted"] = "admitted"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION)
    authorized_at: NonEmptyStr
    authorized_controller_session_id: UuidSessionId | None = None
    admitted_at: NonEmptyStr
    admission_status_artifact_path: NonEmptyStr
    admission_status_sha256: Sha256Hex

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_two(cls, value: int) -> int:
        if value != 2:
            raise ValueError("schema_version must be 2")
        return value


class BlockedState(SchedulerRunBase):
    """Run blocked by failed admission or stale tick fencing."""

    kind: Literal["blocked"] = "blocked"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION)
    blocked_at: NonEmptyStr
    block_reason_kind: NonEmptyStr
    block_reason_summary: NonEmptyStr
    authorized_at: NonEmptyStr | None = None
    authorized_controller_session_id: UuidSessionId | None = None

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_two(cls, value: int) -> int:
        if value != 2:
            raise ValueError("schema_version must be 2")
        return value


def is_codex_implementer_reservation_hold(state: object) -> bool:
    """Identify the narrow unsafe implementer block that permits explicit abort."""

    return (
        isinstance(state, BlockedState)
        and state.context.implementer is not None
        and state.context.implementer.provider == "codex"
        and state.block_reason_kind in CODEX_IMPLEMENTER_RESERVATION_HOLD_BLOCK_KINDS
    )


CURSOR_SDK_RESERVATION_HOLD_BLOCK_KINDS = frozenset(
    {
        "cursor_sdk_create_uncertain",
        "cursor_sdk_send_uncertain",
        "cursor_sdk_native_run_uncertain",
        "cursor_sdk_recovery_deferred",
        "cursor_sdk_termination_uncertain",
        "cursor_sdk_reconciliation_failed",
        "cursor_sdk_reconciliation_evidence_invalid",
        "cursor_sdk_ambiguous_missing",
        "cursor_sdk_creation_readiness_hold",
        "cursor_sdk_ambiguous_multiple",
        "cursor_sdk_native_unavailable",
        "cursor_failure",
    }
)


def is_cursor_sdk_reservation_hold(state: object) -> bool:
    """Identify SDK uncertainty that retains repository ownership until abort."""

    return (
        isinstance(state, BlockedState)
        and isinstance(state.context.cursor, CursorSdkBinding)
        and state.block_reason_kind in CURSOR_SDK_RESERVATION_HOLD_BLOCK_KINDS
    )


class AdmittedRunCheckpoint(DomainModel):
    """Shared admission checkpoint fields for active scheduler runs."""

    authorized_at: NonEmptyStr
    authorized_controller_session_id: UuidSessionId | None = None
    admitted_at: NonEmptyStr
    admission_status_artifact_path: NonEmptyStr
    admission_status_sha256: Sha256Hex


class CodexCapacityContinuation(DomainModel):
    """Versioned role-bound continuation for one Codex capacity wait.

    Historical waits omit this object and remain reviewer waits.
    """

    schema_version: Literal[1] = 1
    role: Literal["implementer", "reviewer"]
    turn: Literal["initial", "correction"]
    prompt_sha256: Sha256Hex
    prompt_artifact_path: NonEmptyStr
    session_id: UuidSessionId | None = None
    wait_intent_path: NonEmptyStr
    wait_intent_sha256: Sha256Hex
    partial_output_path: NonEmptyStr | None = None
    partial_output_sha256: Sha256Hex | None = None
    terminated_attempt_id: NonEmptyStr
    no_session_bootstrap: bool = False

    @model_validator(mode="after")
    def partial_output_binding_complete(self) -> CodexCapacityContinuation:
        if bool(self.partial_output_path) != bool(self.partial_output_sha256):
            raise ValueError("partial output path and digest must appear together")
        return self


class CodexImplementerTimeoutContinuation(DomainModel):
    """Exact same-turn continuation for one authenticated Codex timeout."""

    schema_version: Literal[1] = 1
    policy_version: Literal["codex-implementer-timeout-v1"] = "codex-implementer-timeout-v1"
    turn: Literal["initial", "correction"]
    iteration: int = Field(ge=1)
    prompt_sha256: Sha256Hex
    prompt_artifact_path: NonEmptyStr
    session_id: UuidSessionId
    source_attempt_id: NonEmptyStr
    intent_path: NonEmptyStr
    intent_sha256: Sha256Hex
    retry_generation: int = Field(ge=1)
    automatic_retries: int = Field(ge=0, le=3)
    scheduled_generation: int | None = Field(default=None, ge=1)
    wait_until: NonEmptyStr | None = None

    @field_validator("wait_until")
    @classmethod
    def canonical_timeout_wait_until(cls, value: str | None) -> str | None:
        if value is None:
            return None
        canonical = encode_utc_instant(value)
        if value != canonical:
            raise ValueError("timeout wait_until must use canonical UTC Z encoding")
        return value

    @model_validator(mode="after")
    def scheduled_timeout_fields_consistent(self) -> CodexImplementerTimeoutContinuation:
        if bool(self.scheduled_generation) != bool(self.wait_until):
            raise ValueError("scheduled generation and wait timestamp must appear together")
        if self.scheduled_generation is not None and (
            self.scheduled_generation != self.retry_generation
        ):
            raise ValueError("scheduled generation must match retry generation")
        return self


class CodexWorkflowCheckpoint(DomainModel):
    """Durable Codex review checkpoint carried across Phase 17.5 states."""

    review_iteration: int = Field(default=1)
    reviews_completed: int = Field(default=0)
    reviewer_session_id: UuidSessionId | None = None
    binding_artifact_path: NonEmptyStr | None = None
    binding_artifact_sha256: Sha256Hex | None = None
    bootstrap_uncertainty_reason: NonEmptyStr | None = None
    latest_fix_prompt_path: NonEmptyStr | None = None
    latest_fix_prompt_sha256: Sha256Hex | None = None
    latest_correction_envelope_path: NonEmptyStr | None = None
    latest_correction_envelope_sha256: Sha256Hex | None = None
    latest_review_result_path: NonEmptyStr | None = None
    latest_review_result_sha256: Sha256Hex | None = None
    codex_capacity_wait_started_at: NonEmptyStr | None = None
    capacity_evidence_source: (
        Literal[
            "structured_error",
            "provider_message_limit",
            "post_failure_capacity_probe",
        ]
        | None
    ) = None
    inferred_operational_failure_kind: NonEmptyStr | None = None
    capacity_wait_generation: int = Field(default=0)
    capacity_retry_scheduled_generation: int | None = None
    review_retry_failure_kind: NonEmptyStr | None = None
    review_retry_generation: int = Field(default=0)
    review_retry_scheduled_generation: int | None = None
    last_failed_attempt_id: NonEmptyStr | None = None
    routing_auto_retry_policy_version: NonEmptyStr | None = None
    routing_auto_retry_eligible: bool = False
    routing_auto_retry_authorizations_used: int = Field(default=0)
    routing_auto_retry_due_at: NonEmptyStr | None = None
    routing_auto_retry_exhausted: bool = False
    routing_failure_post_probe_status: Literal["available", "exhausted", "unavailable"] | None = (
        None
    )
    routing_failure_post_probe_reason: NonEmptyStr | None = None
    implementer_session_id: UuidSessionId | None = None
    implementer_binding_artifact_path: NonEmptyStr | None = None
    implementer_binding_artifact_sha256: Sha256Hex | None = None
    capacity_continuation: CodexCapacityContinuation | None = None
    implementer_timeout_continuation: CodexImplementerTimeoutContinuation | None = None
    implementer_timeout_automatic_retries_consumed: int = Field(default=0, ge=0, le=3)
    implementer_no_session_bootstrap_retries: int = Field(default=0)

    @model_serializer(mode="wrap")
    def _serialize_codex_checkpoint(
        self,
        handler: Callable[[CodexWorkflowCheckpoint], dict[str, object]],
    ) -> dict[str, object]:
        data = handler(self)
        if self.capacity_continuation is None:
            data.pop("capacity_continuation", None)
        if self.implementer_timeout_continuation is None:
            data.pop("implementer_timeout_continuation", None)
        if self.implementer_timeout_automatic_retries_consumed == 0:
            data.pop("implementer_timeout_automatic_retries_consumed", None)
        if self.implementer_no_session_bootstrap_retries == 0:
            data.pop("implementer_no_session_bootstrap_retries", None)
        return data

    @field_validator(
        "review_iteration",
        "reviews_completed",
        "review_retry_generation",
        "capacity_wait_generation",
        "routing_auto_retry_authorizations_used",
        "implementer_timeout_automatic_retries_consumed",
        "implementer_no_session_bootstrap_retries",
        mode="before",
    )
    @classmethod
    def non_negative_review_counters(cls, value: object) -> object:
        if isinstance(value, bool):
            raise ValueError("review counters must be integers")
        if isinstance(value, float):
            raise ValueError("review counters must be integers")
        if isinstance(value, str):
            raise ValueError("review counters must be integers")
        return value

    @field_validator(
        "review_iteration",
        "reviews_completed",
        "review_retry_generation",
        "capacity_wait_generation",
        "routing_auto_retry_authorizations_used",
        "implementer_timeout_automatic_retries_consumed",
        "implementer_no_session_bootstrap_retries",
    )
    @classmethod
    def non_negative_review_counters_int(cls, value: int) -> int:
        if value < 0:
            raise ValueError("review counters must be >= 0")
        return value

    @field_validator("routing_auto_retry_due_at")
    @classmethod
    def canonical_routing_due_at(cls, value: str | None) -> str | None:
        if value is None:
            return None
        canonical = encode_utc_instant(value)
        if value != canonical:
            raise ValueError("routing_auto_retry_due_at must use canonical UTC Z encoding")
        return value

    @field_validator("routing_failure_post_probe_reason")
    @classmethod
    def routing_probe_reason_allowed(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value not in ROUTING_FAILURE_POST_PROBE_REASONS:
            raise ValueError("routing_failure_post_probe_reason is not supported")
        return value

    @field_validator("routing_auto_retry_policy_version")
    @classmethod
    def routing_policy_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if value != ROUTING_AUTO_RETRY_POLICY_VERSION:
            raise ValueError("routing_auto_retry_policy_version is not supported")
        return value

    @field_validator("routing_auto_retry_eligible", "routing_auto_retry_exhausted", mode="before")
    @classmethod
    def strict_routing_bools(cls, value: object) -> object:
        if value is not None and not isinstance(value, bool):
            raise ValueError("routing retry boolean fields must be booleans")
        return value

    @model_validator(mode="after")
    def routing_auto_retry_fields_consistent(self) -> CodexWorkflowCheckpoint:
        assert_distinct_implementer_and_reviewer_sessions(
            self.implementer_session_id,
            self.reviewer_session_id,
        )
        if bool(self.implementer_binding_artifact_path) != bool(
            self.implementer_binding_artifact_sha256
        ):
            raise ValueError("implementer binding artifact path and digest must appear together")
        if isinstance(self.routing_auto_retry_authorizations_used, bool):
            raise ValueError("routing_auto_retry_authorizations_used must be an integer")
        if self.routing_auto_retry_authorizations_used < 0:
            raise ValueError("routing_auto_retry_authorizations_used must be >= 0")
        if self.routing_auto_retry_due_at and not self.routing_auto_retry_eligible:
            raise ValueError("routing_auto_retry_due_at requires routing_auto_retry_eligible")
        if self.routing_auto_retry_eligible:
            if self.review_retry_failure_kind != FAILURE_KIND_CODEX_WORKSPACE_ROUTING_TIMEOUT:
                raise ValueError("routing_auto_retry_eligible requires routing failure kind")
            if self.routing_auto_retry_policy_version != ROUTING_AUTO_RETRY_POLICY_VERSION:
                raise ValueError("routing_auto_retry_eligible requires fixed policy version")
            if not self.reviewer_session_id:
                raise ValueError("routing_auto_retry_eligible requires bound reviewer identity")
            if self.review_retry_generation < 1:
                raise ValueError(
                    "routing_auto_retry_eligible requires active review_retry_generation"
                )
            if not self.routing_auto_retry_due_at:
                raise ValueError("routing_auto_retry_eligible requires routing_auto_retry_due_at")
            if (
                self.review_retry_scheduled_generation is not None
                and self.review_retry_scheduled_generation == self.review_retry_generation
            ):
                raise ValueError(
                    "routing_auto_retry_eligible cannot remain after authorization for generation"
                )
        if self.routing_auto_retry_exhausted and self.routing_auto_retry_eligible:
            raise ValueError("routing_auto_retry_exhausted cannot be eligible")
        if self.routing_auto_retry_authorizations_used > ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS:
            raise ValueError("routing_auto_retry_authorizations_used exceeds policy limit")
        if (
            self.routing_auto_retry_eligible
            and self.routing_auto_retry_authorizations_used >= ROUTING_AUTO_RETRY_MAX_AUTHORIZATIONS
        ):
            raise ValueError("routing_auto_retry_eligible requires remaining allowance")
        if (
            self.review_retry_scheduled_generation is not None
            and self.review_retry_scheduled_generation != self.review_retry_generation
        ):
            raise ValueError("review_retry_scheduled_generation must match review_retry_generation")
        return self


class ReviewRecoveryLineage(DomainModel):
    """Immutable lineage for a scheduler review-recovery successor."""

    source_run_id: NonEmptyStr
    source_block_reason_kind: NonEmptyStr
    source_review_iteration: int
    source_staged_patch_sha256: Sha256Hex
    source_failed_attempt_id: NonEmptyStr | None = None
    created_at: NonEmptyStr

    @field_validator("source_review_iteration")
    @classmethod
    def review_iteration_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("source_review_iteration must be >= 1")
        return value


class CursorSdkRuntimeBinding(DomainModel):
    """Durable exact SDK agent/run identity without machine-local private paths."""

    schema_version: Literal[1, 2] = 1
    runtime: Literal["sdk-local"] = "sdk-local"
    conversation_owner_run_id: NonEmptyStr
    conversation_key: Sha256Hex
    agent_id: NonEmptyStr
    native_run_id: NonEmptyStr | None = None
    identity_artifact_path: NonEmptyStr
    identity_artifact_sha256: Sha256Hex
    latest_journal_path: NonEmptyStr
    latest_journal_sha256: Sha256Hex
    store_backend: Literal["sqlite"] | None = None
    native_store_layout_version: Literal[1] | None = None

    @model_validator(mode="after")
    def storage_matches_version(self) -> CursorSdkRuntimeBinding:
        if self.schema_version == 1:
            if self.store_backend is not None or self.native_store_layout_version is not None:
                raise ValueError("historical SDK runtime must not include storage fields")
        elif self.store_backend != "sqlite" or self.native_store_layout_version != 1:
            raise ValueError("SDK runtime v2 requires SQLite native layout v1")
        return self

    @model_serializer(mode="wrap")
    def _serialize_sdk_runtime(
        self, handler: Callable[[CursorSdkRuntimeBinding], dict[str, object]]
    ) -> dict[str, object]:
        data = handler(self)
        if self.schema_version == 1:
            data.pop("store_backend", None)
            data.pop("native_store_layout_version", None)
        return data

    @field_validator("agent_id")
    @classmethod
    def valid_agent_id(cls, value: str) -> str:
        if not _CURSOR_SDK_AGENT_ID.fullmatch(value):
            raise ValueError("agent_id must be an exact Cursor SDK UUID identity")
        return value

    @field_validator("native_run_id")
    @classmethod
    def valid_native_run_id(cls, value: str | None) -> str | None:
        if value is not None and not _CURSOR_SDK_RUN_ID.fullmatch(value):
            raise ValueError("native_run_id must be an exact Cursor SDK run identity")
        return value


class CursorSdkRecoveryPending(DomainModel):
    """Durable fence between a failed SDK worker and native reconciliation."""

    schema_version: Literal[1] = 1
    recovery_key: Sha256Hex
    source_attempt_id: NonEmptyStr
    source_dispatch_id: NonEmptyStr
    turn_kind: Literal["initial", "correction"]
    prompt_path: NonEmptyStr
    prompt_sha256: Sha256Hex
    source_journal_path: NonEmptyStr
    source_journal_sha256: Sha256Hex
    native_run_id: NonEmptyStr | None = None
    failure_class: Literal["timeout", "capacity", "failure", "worker_lost", "ambiguous"]
    retry_after_seconds: int | None = Field(default=None, ge=1, le=86_400)

    @field_validator("native_run_id")
    @classmethod
    def valid_pending_native_run_id(cls, value: str | None) -> str | None:
        if value is not None and not _CURSOR_SDK_RUN_ID.fullmatch(value):
            raise ValueError("native_run_id must be an exact Cursor SDK run identity")
        return value

    @field_validator("retry_after_seconds", mode="before")
    @classmethod
    def strict_retry_after(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("retry_after_seconds must be a JSON integer")
        return value

    @model_validator(mode="after")
    def retry_after_requires_capacity(self) -> CursorSdkRecoveryPending:
        if self.retry_after_seconds is not None and self.failure_class != "capacity":
            raise ValueError("retry_after_seconds requires capacity failure")
        return self


class CursorWorkflowCheckpoint(DomainModel):
    """Durable cursor/staging checkpoint carried across Phase 17.4 states."""

    iteration: int = Field(default=1)
    chat_id: UuidSessionId | None = None
    chat_artifact_path: NonEmptyStr | None = None
    chat_artifact_sha256: Sha256Hex | None = None
    original_prompt_path: NonEmptyStr | None = None
    original_prompt_sha256: Sha256Hex | None = None
    continuation_envelope_path: NonEmptyStr | None = None
    continuation_envelope_sha256: Sha256Hex | None = None
    usage_limit_fingerprint_path: NonEmptyStr | None = None
    usage_limit_fingerprint_sha256: Sha256Hex | None = None
    cursor_output_fingerprint_path: NonEmptyStr | None = None
    cursor_output_fingerprint_sha256: Sha256Hex | None = None
    staged_patch_path: NonEmptyStr | None = None
    staged_patch_sha256: Sha256Hex | None = None
    wait_until: NonEmptyStr | None = None
    timeout_attempt_id: NonEmptyStr | None = None
    timeout_automatic_retries: int = Field(default=0, ge=0, le=3)
    sdk: CursorSdkRuntimeBinding | None = None
    sdk_recovery_pending: CursorSdkRecoveryPending | None = None
    sdk_reconciliation_path: NonEmptyStr | None = None
    sdk_reconciliation_sha256: Sha256Hex | None = None

    @field_validator("iteration")
    @classmethod
    def iteration_positive(cls, value: int) -> int:
        if value < 1:
            raise ValueError("iteration must be >= 1")
        return value

    @model_serializer(mode="wrap")
    def _serialize_cursor_checkpoint(
        self,
        handler: Callable[[CursorWorkflowCheckpoint], dict[str, object]],
    ) -> dict[str, object]:
        data = handler(self)
        if self.sdk is None:
            data.pop("sdk", None)
        if self.sdk_recovery_pending is None:
            data.pop("sdk_recovery_pending", None)
        if self.sdk_reconciliation_path is None:
            data.pop("sdk_reconciliation_path", None)
            data.pop("sdk_reconciliation_sha256", None)
        return data

    @model_validator(mode="after")
    def sdk_recovery_bindings(self) -> CursorWorkflowCheckpoint:
        if bool(self.sdk_reconciliation_path) != bool(self.sdk_reconciliation_sha256):
            raise ValueError("SDK reconciliation path and digest must appear together")
        if self.sdk_recovery_pending is not None and self.sdk is None:
            raise ValueError("SDK reconciliation requires an exact SDK identity")
        return self


def _schema_version_is_four(value: int) -> int:
    if value != SCHEDULER_STATE_SCHEMA_VERSION_V4:
        raise ValueError("schema_version must be 4")
    return value


class PreflightCompleteState(SchedulerRunBase):
    """Run that passed bounded preflight and tool compatibility probes."""

    kind: Literal["preflight_complete"] = "preflight_complete"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint = Field(default_factory=CursorWorkflowCheckpoint)
    codex: CodexWorkflowCheckpoint | None = None

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_serializer(mode="wrap")
    def _serialize_preflight_complete(
        self,
        handler: Callable[[PreflightCompleteState], dict[str, object]],
    ) -> dict[str, object]:
        data = handler(self)
        if self.codex is None:
            data.pop("codex", None)
        return data


class CursorReadyState(SchedulerRunBase):
    """Run with a persisted exact Cursor chat ID bound for turns."""

    kind: Literal["cursor_ready"] = "cursor_ready"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint = Field(default_factory=CodexWorkflowCheckpoint)

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def chat_id_required(self) -> CursorReadyState:
        if resolved_implementer_provider(self.context) == "codex":
            if self.cursor.chat_id or self.cursor.sdk:
                raise ValueError("codex implementer cursor_ready must not bind Cursor identity")
            return self
        if isinstance(self.context.cursor, CursorSdkBinding):
            if self.cursor.chat_id or self.cursor.sdk is None:
                raise ValueError("Cursor SDK ready state requires only SDK identity")
            return self
        if not self.cursor.chat_id:
            raise ValueError("cursor_ready requires chat_id")
        return self


class WaitingUsageLimitState(SchedulerRunBase):
    """Run waiting for provider retry-after or the five-hour fallback."""

    kind: Literal["waiting_usage_limit"] = "waiting_usage_limit"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint = Field(default_factory=CodexWorkflowCheckpoint)

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def usage_limit_fields_required(self) -> WaitingUsageLimitState:
        if isinstance(self.context.cursor, CursorSdkBinding):
            if self.cursor.sdk is None:
                raise ValueError("Cursor SDK usage wait requires exact SDK identity")
            if not self.cursor.wait_until:
                raise ValueError("Cursor SDK usage wait requires wait_until")
            if not self.cursor.original_prompt_path or not self.cursor.original_prompt_sha256:
                raise ValueError("Cursor SDK usage wait requires exact prompt binding")
            if not self.cursor.sdk_reconciliation_path or not self.cursor.sdk_reconciliation_sha256:
                raise ValueError("Cursor SDK usage wait requires reconciliation evidence")
            return self
        if not self.cursor.chat_id:
            raise ValueError("waiting_usage_limit requires chat_id")
        if not self.cursor.wait_until:
            raise ValueError("waiting_usage_limit requires wait_until")
        if not self.cursor.usage_limit_fingerprint_path:
            raise ValueError("waiting_usage_limit requires usage_limit fingerprint")
        if not self.cursor.original_prompt_path:
            raise ValueError("waiting_usage_limit requires original prompt binding")
        return self


class WaitingCodexCapacityState(SchedulerRunBase):
    """Run waiting for Codex account capacity for its bound pending role."""

    kind: Literal["waiting_codex_capacity"] = "waiting_codex_capacity"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def capacity_wait_fields_required(self) -> WaitingCodexCapacityState:
        if not self.codex.codex_capacity_wait_started_at:
            raise ValueError("waiting_codex_capacity requires capacity wait timestamp")
        continuation = self.codex.capacity_continuation
        if continuation is not None and continuation.role == "implementer":
            return self
        if not self.codex.reviewer_session_id:
            raise ValueError("waiting_codex_capacity requires bound reviewer identity")
        if not self.cursor.staged_patch_path or not self.cursor.staged_patch_sha256:
            raise ValueError("waiting_codex_capacity requires staged patch artifacts")
        return self


class PendingSequenceReviewRecoveryState(SchedulerRunBase):
    """Sequence recovery successor materialized but not yet adopted as the sequence leaf."""

    kind: Literal["pending_sequence_review_recovery"] = "pending_sequence_review_recovery"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint = Field(default_factory=CodexWorkflowCheckpoint)
    recovery: ReviewRecoveryLineage | None = None
    sequence_replacement_sequence_id: NonEmptyStr
    sequence_replacement_recovery_key: NonEmptyStr
    sequence_replacement_source_run_id: NonEmptyStr

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def pending_sequence_recovery_fields_required(self) -> PendingSequenceReviewRecoveryState:
        if not self.cursor.staged_patch_path or not self.cursor.staged_patch_sha256:
            raise ValueError("pending_sequence_review_recovery requires staged patch artifacts")
        if not self.codex.reviewer_session_id:
            raise ValueError("pending_sequence_review_recovery requires bound reviewer identity")
        return self


class AwaitingCodexReviewState(SchedulerRunBase):
    """Run staged and waiting for Phase 17.5 Codex review bootstrap or resume."""

    kind: Literal["awaiting_codex_review"] = "awaiting_codex_review"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint = Field(default_factory=CodexWorkflowCheckpoint)
    recovery: ReviewRecoveryLineage | None = None

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def staging_fields_required(self) -> AwaitingCodexReviewState:
        if not self.cursor.staged_patch_path or not self.cursor.staged_patch_sha256:
            raise ValueError("awaiting_codex_review requires staged patch artifacts")
        if self.codex.bootstrap_uncertainty_reason:
            raise ValueError("awaiting_codex_review cannot carry bootstrap uncertainty")
        return self


class WaitingCodexReviewRetryState(SchedulerRunBase):
    """Run waiting for an explicit operator Codex review retry."""

    kind: Literal["waiting_codex_review_retry"] = "waiting_codex_review_retry"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint
    recovery: ReviewRecoveryLineage | None = None

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def retry_wait_fields_required(self) -> WaitingCodexReviewRetryState:
        if not self.cursor.staged_patch_path or not self.cursor.staged_patch_sha256:
            raise ValueError("waiting_codex_review_retry requires staged patch artifacts")
        if not self.codex.reviewer_session_id:
            raise ValueError("waiting_codex_review_retry requires bound reviewer identity")
        if not self.codex.review_retry_failure_kind:
            raise ValueError("waiting_codex_review_retry requires review_retry_failure_kind")
        if not self.codex.last_failed_attempt_id:
            raise ValueError("waiting_codex_review_retry requires last_failed_attempt_id")
        if self.codex.review_retry_generation < 1:
            raise ValueError("waiting_codex_review_retry requires review_retry_generation >= 1")
        return self


class WaitingForCursorFixState(SchedulerRunBase):
    """Run waiting for a Cursor correction turn after actionable Codex findings."""

    kind: Literal["waiting_for_cursor_fix"] = "waiting_for_cursor_fix"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def fix_prompt_required(self) -> WaitingForCursorFixState:
        if not self.codex.reviewer_session_id:
            raise ValueError("waiting_for_cursor_fix requires bound reviewer identity")
        if not self.codex.latest_fix_prompt_path or not self.codex.latest_fix_prompt_sha256:
            raise ValueError("waiting_for_cursor_fix requires persisted fix prompt")
        return self


class CheckpointPendingState(SchedulerRunBase):
    """Sequence-bound non-final run awaiting reviewed-tree checkpoint and handoff."""

    kind: Literal["checkpoint_pending"] = "checkpoint_pending"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint
    accepted_outcome: Literal["completed", "completed_with_residual_risk"]
    checkpoint_intent_artifact_path: NonEmptyStr
    checkpoint_intent_sha256: Sha256Hex
    checkpoint_trusted_tree_sha256: Sha256Hex

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def checkpoint_pending_fields_required(self) -> CheckpointPendingState:
        if self.context.sequence is None:
            raise ValueError("checkpoint_pending requires sequence binding")
        if not self.codex.reviewer_session_id:
            raise ValueError("checkpoint_pending requires bound reviewer identity")
        if not self.cursor.staged_patch_path or not self.cursor.staged_patch_sha256:
            raise ValueError("checkpoint_pending requires staged patch artifacts")
        if not self.codex.latest_review_result_path or not self.codex.latest_review_result_sha256:
            raise ValueError("checkpoint_pending requires latest review result binding")
        return self


class CompletedState(SchedulerRunBase):
    """Run completed with no actionable findings and acceptable tests status."""

    kind: Literal["completed"] = "completed"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def reviewer_bound(self) -> CompletedState:
        if not self.codex.reviewer_session_id:
            raise ValueError("completed requires bound reviewer identity")
        return self


class CompletedWithResidualRiskState(SchedulerRunBase):
    """Run completed with no actionable findings but residual test risk."""

    kind: Literal["completed_with_residual_risk"] = "completed_with_residual_risk"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def reviewer_bound(self) -> CompletedWithResidualRiskState:
        if not self.codex.reviewer_session_id:
            raise ValueError("completed_with_residual_risk requires bound reviewer identity")
        return self


class AbortedState(SchedulerRunBase):
    """Run aborted by operator request; preserves frozen context and checkpoints."""

    kind: Literal["aborted"] = "aborted"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    aborted_at: NonEmptyStr
    abort_reason: NonEmptyStr
    prior_state_kind: NonEmptyStr
    checkpoint: AdmittedRunCheckpoint | None = None
    cursor: CursorWorkflowCheckpoint | None = None
    codex: CodexWorkflowCheckpoint | None = None
    authorized_at: NonEmptyStr | None = None
    authorized_controller_session_id: UuidSessionId | None = None

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)


class MaxIterationsReachedState(SchedulerRunBase):
    """Run reached the review iteration budget with actionable findings remaining."""

    kind: Literal["max_iterations_reached"] = "max_iterations_reached"
    schema_version: int = Field(default=SCHEDULER_STATE_SCHEMA_VERSION_V4)
    checkpoint: AdmittedRunCheckpoint
    cursor: CursorWorkflowCheckpoint
    codex: CodexWorkflowCheckpoint

    @field_validator("schema_version")
    @classmethod
    def schema_version_is_four(cls, value: int) -> int:
        return _schema_version_is_four(value)

    @model_validator(mode="after")
    def reviewer_bound(self) -> MaxIterationsReachedState:
        if not self.codex.reviewer_session_id:
            raise ValueError("max_iterations_reached requires bound reviewer identity")
        return self


def _scheduler_state_discriminator(value: object) -> str:
    if isinstance(value, dict):
        kind = value.get("kind")
        if isinstance(kind, str):
            return kind
    kind = getattr(value, "kind", None)
    if isinstance(kind, str):
        return kind
    raise ValueError("scheduler state payload must include kind")


SchedulerState = Annotated[
    Annotated[SubmittedState, Tag("queued")]
    | Annotated[AuthorizedState, Tag("authorized")]
    | Annotated[AdmittedState, Tag("admitted")]
    | Annotated[PreflightCompleteState, Tag("preflight_complete")]
    | Annotated[CursorReadyState, Tag("cursor_ready")]
    | Annotated[WaitingUsageLimitState, Tag("waiting_usage_limit")]
    | Annotated[WaitingCodexCapacityState, Tag("waiting_codex_capacity")]
    | Annotated[PendingSequenceReviewRecoveryState, Tag("pending_sequence_review_recovery")]
    | Annotated[AwaitingCodexReviewState, Tag("awaiting_codex_review")]
    | Annotated[WaitingCodexReviewRetryState, Tag("waiting_codex_review_retry")]
    | Annotated[WaitingForCursorFixState, Tag("waiting_for_cursor_fix")]
    | Annotated[CheckpointPendingState, Tag("checkpoint_pending")]
    | Annotated[CompletedState, Tag("completed")]
    | Annotated[CompletedWithResidualRiskState, Tag("completed_with_residual_risk")]
    | Annotated[MaxIterationsReachedState, Tag("max_iterations_reached")]
    | Annotated[AbortedState, Tag("aborted")]
    | Annotated[BlockedState, Tag("blocked")],
    Discriminator(_scheduler_state_discriminator),
]

SCHEDULER_TERMINAL_STATE_KINDS = frozenset(
    {
        "completed",
        "completed_with_residual_risk",
        "max_iterations_reached",
        "aborted",
        "blocked",
    }
)

SCHEDULER_ABORTABLE_STATE_KINDS = frozenset(
    {
        "queued",
        "authorized",
        "admitted",
        "preflight_complete",
        "cursor_ready",
        "waiting_usage_limit",
        "waiting_codex_capacity",
        "awaiting_codex_review",
        "waiting_codex_review_retry",
        "waiting_for_cursor_fix",
        "checkpoint_pending",
    }
)

SUBMITTED_CONTEXT_ADAPTER: TypeAdapter[SubmittedRunContext] = TypeAdapter(SubmittedRunContext)
SUBMITTED_STATE_ADAPTER: TypeAdapter[SubmittedState] = TypeAdapter(SubmittedState)
SCHEDULER_STATE_ADAPTER: TypeAdapter[SchedulerState] = TypeAdapter(SchedulerState)


def parse_submitted_state(payload: object) -> SubmittedState:
    return SUBMITTED_STATE_ADAPTER.validate_python(payload)


def parse_scheduler_state(
    payload: object,
) -> (
    SubmittedState
    | AuthorizedState
    | AdmittedState
    | PreflightCompleteState
    | CursorReadyState
    | WaitingUsageLimitState
    | WaitingCodexCapacityState
    | PendingSequenceReviewRecoveryState
    | AwaitingCodexReviewState
    | WaitingCodexReviewRetryState
    | WaitingForCursorFixState
    | CheckpointPendingState
    | CompletedState
    | CompletedWithResidualRiskState
    | MaxIterationsReachedState
    | AbortedState
    | BlockedState
):
    if isinstance(
        payload,
        (
            SubmittedState,
            AuthorizedState,
            AdmittedState,
            PreflightCompleteState,
            CursorReadyState,
            WaitingUsageLimitState,
            WaitingCodexCapacityState,
            PendingSequenceReviewRecoveryState,
            AwaitingCodexReviewState,
            WaitingCodexReviewRetryState,
            WaitingForCursorFixState,
            CheckpointPendingState,
            CompletedState,
            CompletedWithResidualRiskState,
            MaxIterationsReachedState,
            AbortedState,
            BlockedState,
        ),
    ):
        return payload
    return SCHEDULER_STATE_ADAPTER.validate_python(payload)


def resolved_implementer_provider(context: SubmittedRunContext) -> Literal["cursor", "codex"]:
    """Historical contexts omit implementer metadata and remain Cursor."""

    if context.implementer is None:
        return "cursor"
    return context.implementer.provider


def submission_identity_payload(context: SubmittedRunContext) -> dict[str, object]:
    """Canonical identity fields for idempotency (excludes run_id and timestamps)."""

    payload = context.model_dump(mode="json")
    controller = payload.get("controller")
    if isinstance(controller, dict):
        controller_payload = dict(controller)
        controller_payload.pop("controller_session_id", None)
        payload["controller"] = controller_payload
    return payload


def legacy_submission_identity_payload(context: SubmittedRunContext) -> dict[str, object]:
    """Historical idempotency identity including optional controller provenance."""

    return context.model_dump(mode="json")
