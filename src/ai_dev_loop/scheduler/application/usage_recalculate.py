"""Read-only historical usage preview. Check never migrates or writes."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sqlite3
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast
from uuid import UUID

from ai_dev_loop.errors import ValidationError as AppValidationError
from ai_dev_loop.integration_api.process_output_auth import (
    ProcessOutputIntegrityError,
    authenticate_process_attempt,
)
from ai_dev_loop.scheduler.application.codex_rollout import inspect_authenticated_prefixes
from ai_dev_loop.scheduler.application.codex_rollout_recovery import (
    RecoveryAttempt,
    RecoveryCache,
    recover_codex_attempts,
)
from ai_dev_loop.scheduler.application.codex_usage import authenticated_key
from ai_dev_loop.scheduler.application.contracts import (
    SchedulerEngineError,
    SchedulerEngineErrorKind,
)
from ai_dev_loop.scheduler.application.cursor_sdk_journal import authenticate_sdk_recovery_journal
from ai_dev_loop.scheduler.application.cursor_usage import (
    _metadata_events,
    _metadata_totals,
    _verify_sdk_run,
    confirmed_unsent,
    direct_unsent,
    interrupted_sdk_usage,
    restore_publication,
    sdk_event_parts,
    unsent_preflight,
    verify_sdk_usage,
)
from ai_dev_loop.scheduler.application.token_usage_capture import MAX_USAGE_OBSERVATION_BYTES
from ai_dev_loop.scheduler.application.token_usage_query import (
    _INFERENCE_EFFECTS,
    _validated_codex_selection,
    _validated_fact_payload,
    _validated_observations,
    configured_model_from_invocation,
)
from ai_dev_loop.scheduler.application.usage_ingestion import _binding, _fence, _ledger_binding
from ai_dev_loop.scheduler.domain.codex_attribution import (
    ChainState,
    copy_chain_state,
    observe_chain_point,
)
from ai_dev_loop.scheduler.domain.codex_contract import (
    BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND,
    BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND,
    CODEX_ATTEMPT_EFFECT_KINDS,
    IMPLEMENTER_ATTEMPT_EFFECT_KINDS,
    MAX_CODEX_EVENTS_ARTIFACT_BYTES,
)
from ai_dev_loop.scheduler.domain.codex_usage import (
    CodexBoundary,
    CodexRevision,
    RolloutClosure,
    RolloutInterval,
    RolloutPrefix,
    attribute,
    difference,
    endpoint,
    merge_snapshot,
    session_key,
)
from ai_dev_loop.scheduler.domain.common import payload_sha256
from ai_dev_loop.scheduler.domain.cursor_contract import (
    MAX_CURSOR_EVENTS_ARTIFACT_BYTES,
    RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND,
    cursor_sdk_attempt_journal_rel,
    cursor_sdk_attempt_metadata_rel,
)
from ai_dev_loop.scheduler.domain.token_usage import (
    CursorEventBatch,
    CursorEvidence,
    NormalizedUsage,
    ProviderNativeUsage,
    UsageObservationV1,
    confirm_cursor_usage,
    cursor_event_union,
    cursor_extends,
    cursor_reasoning_fits,
    normalize_cursor_usage,
    usage_observation_id,
    usage_observation_rel,
)
from ai_dev_loop.scheduler.domain.usage_facts import UsageFactPayloadV1, canonical_sha256
from ai_dev_loop.scheduler.domain.usage_publication import PublicationReceipt
from ai_dev_loop.scheduler.domain.usage_recalculate import (
    CODEX_ROLLOUT_RECALCULATE_VERSION,
    HISTORY_RECALCULATE_VERSION,
    RecalculateAttempt,
    RecalculateReceipt,
    RecalculateSummary,
    UsageAmount,
    add_known,
    amount_from_native_codex,
    amount_from_normalized,
    authorized_digest,
    detect_cursor_cli_usage,
    detect_cursor_sdk_usage,
    empty_amount,
    input_fingerprint,
    inspect_codex_jsonl,
    parse_cursor_cli_jsonl,
    proposal_fingerprint,
    public_code,
    public_rollout_error,
    redact_preview_text,
    relative_source_path,
)
from ai_dev_loop.scheduler.infrastructure.codex_usage import historical, predecessor
from ai_dev_loop.scheduler.infrastructure.paths import (
    default_artifact_root,
    default_engine_db_path,
    resolve_run_relative_path,
)
from ai_dev_loop.scheduler.infrastructure.protected_artifacts import ProtectedArtifactError
from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
    ArtifactHashMismatch,
    ReadOnlyProtectedArtifactStore,
)
from ai_dev_loop.scheduler.infrastructure.sqlite_store import (
    CODEX_USAGE_SCHEMA_VERSION,
    USAGE_PUBLICATION_SCHEMA_VERSION,
    USAGE_STATISTICS_SCHEMA_VERSION,
    SqliteSchedulerStore,
)

_OPAQUE_SESSION_KEY = re.compile(r"^[0-9a-f]{64}$")

_MAX_BOUND = 100_000
_DEFAULT_BATCH_SIZE = 32
_DEFAULT_MAX_ATTEMPTS = 100_000
_TERMINAL = frozenset({"completed", "failed", "cancelled", "uncertain"})
_ACTIVE = frozenset({"launching", "active"})
_SOURCE_LIMIT = max(MAX_CURSOR_EVENTS_ARTIFACT_BYTES, MAX_CODEX_EVENTS_ARTIFACT_BYTES)
_RECONCILIATION_RECORD_LIMIT = 1024 * 1024
_LINEAGE_TABLES = (
    ("scheduler_review_recovery_successors", "source_run_id", "successor_run_id", None),
    ("scheduler_cursor_initial_recoveries", "source_run_id", "successor_run_id", "ready"),
    ("scheduler_codex_implementer_recoveries", "source_run_id", "successor_run_id", "ready"),
)
_BOOTSTRAP = frozenset(
    {BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND, BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND}
)
_ABSENT_MARKERS = ("missing", "not found")
_INTEGRITY_MARKERS = (
    "mismatch",
    "symlink",
    "unsafe",
    "not safe",
    "contained",
    "escapes",
    "validation failed",
    "disagrees",
    "incomplete",
    "digest",
    "sha256",
    "journal",
    "invalid",
)


@dataclass(frozen=True)
class UsageRecalculateRequest:
    mode: Literal["check", "apply", "resume", "revert"]
    scope: Literal["all"]
    batch_size: int = _DEFAULT_BATCH_SIZE
    offset: int = 0
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS
    expected_digest: str | None = None
    resume_job_id: str | None = None
    revert_revision: str | None = None
    include_codex_rollouts: bool = False


@dataclass
class _Draft:
    run_id: str
    attempt_id: str
    project_name: str | None
    sequence_id: str | None
    lineage_root: str | None
    provider: Literal["cursor", "codex"] | None
    role: Literal["implementer", "reviewer"] | None
    stage: Literal["initial", "correction", "review"] | None
    configured_model: str | None
    classification: str
    original: UsageAmount
    observed_cumulative: UsageAmount
    corrected: UsageAmount
    excluded: UsageAmount
    exclusion_causes: list[str]
    missing_evidence: list[str]
    diagnostics: list[str]
    source_digests: list[str]
    prefix_digests: list[str]
    correctable: bool
    # Internal only. A repeated read of the same binding is one dependency.
    artifact_evidence: set[tuple[str, str, str, str]] = field(default_factory=set)
    sdk_dependencies: set[tuple[str, str, int]] = field(default_factory=set)
    session: str | None = None
    endpoint: ProviderNativeUsage | None = None
    first_snapshot: ProviderNativeUsage | None = None
    native_original: int | None = None
    causal_order: int = 0
    inference: bool = False
    from_selection: bool = False
    bootstrap: bool = False
    previous_attempt_id: str | None = None
    publisher_attempt_id: str | None = None
    effect_kind: str | None = None
    dispatch_id: str | None = None
    fact_digest: str | None = None
    binding_digest: str | None = None
    revision_digest: str | None = None
    boundary_digest: str | None = None
    settlement: str | None = None
    scope: Literal["session", "turn", "unverified"] = "unverified"
    closed: bool = False
    diagnostic: str | None = None
    rollout: RolloutInterval | None = None
    local_increment: ProviderNativeUsage | None = None
    observations: tuple[UsageObservationV1, ...] = ()
    status: str = ""
    technical_error: bool = False
    reused_origin: bool = False
    fence: str | None = None
    envelope: str | None = None
    launch_digest: str | None = None
    source_digest: str | None = None
    bound: CodexBoundary | None = None
    revision: CodexRevision | None = None
    extra: dict[str, object] = field(default_factory=dict)
    fallback_base: ProviderNativeUsage | None = None
    fallback_task: RolloutClosure | None = None
    ordinal: int = 0
    checkpoint_corrupt: bool = False
    observation_native: ProviderNativeUsage | None = None
    proven: UsageAmount | None = None
    recovered_amount: UsageAmount | None = None
    recovered: bool = False
    launch_at: str | None = None
    completed_at: str | None = None
    stdout_turn: str | None = None
    stdout_ambiguous: bool = False
    launch_prefix: RolloutPrefix | None = None


def parse_usage_recalculate_request(
    *,
    all_runs: bool,
    check: bool,
    apply: bool = False,
    resume_job_id: str | None = None,
    revert: str | None = None,
    expected_digest: str | None = None,
    batch_size: int = _DEFAULT_BATCH_SIZE,
    offset: int = 0,
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
    include_codex_rollouts: bool = False,
) -> UsageRecalculateRequest:
    modes = [check, apply, resume_job_id is not None, revert is not None]
    if sum(bool(item) for item in modes) != 1:
        raise AppValidationError(
            "usage recalculate requires exactly one of --check, --apply, --resume, or --revert"
        )
    if not _valid_bound(batch_size) or not _valid_bound(max_attempts):
        raise AppValidationError("usage recalculate bounds must be integers from 1 to 100000")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0 or offset > _MAX_BOUND:
        raise AppValidationError("usage recalculate offset must be an integer from 0 to 100000")
    if expected_digest is not None and not _valid_digest(expected_digest):
        raise AppValidationError("usage recalculate digest must be a SHA-256 hex digest")
    if resume_job_id is not None and not _valid_job_id(resume_job_id):
        raise AppValidationError("usage recalculate job id is invalid")
    if revert is not None and revert != "historical" and not _valid_digest(revert):
        raise AppValidationError("usage recalculate revision id is invalid")
    if check:
        if not all_runs:
            raise AppValidationError("usage recalculate requires --all and --check")
        if expected_digest is not None:
            raise AppValidationError("usage recalculate --check cannot take --expected-digest")
        return UsageRecalculateRequest(
            mode="check",
            scope="all",
            batch_size=batch_size,
            offset=offset,
            max_attempts=max_attempts,
            include_codex_rollouts=include_codex_rollouts,
        )
    if apply:
        if not all_runs:
            raise AppValidationError("usage recalculate apply requires --all")
        if expected_digest is None:
            raise AppValidationError("usage recalculate apply requires --expected-digest")
        if offset:
            raise AppValidationError("usage recalculate apply cannot take --offset")
        return UsageRecalculateRequest(
            mode="apply",
            scope="all",
            batch_size=batch_size,
            max_attempts=max_attempts,
            expected_digest=expected_digest,
            include_codex_rollouts=include_codex_rollouts,
        )
    if resume_job_id is not None:
        if expected_digest is not None or all_runs or offset or include_codex_rollouts:
            raise AppValidationError(
                "usage recalculate --resume cannot change the original proposal"
            )
        return UsageRecalculateRequest(
            mode="resume",
            scope="all",
            batch_size=batch_size,
            max_attempts=max_attempts,
            resume_job_id=resume_job_id,
        )
    if include_codex_rollouts:
        raise AppValidationError(
            "usage recalculate --include-codex-rollouts requires --check or --apply"
        )
    if not expected_digest:
        raise AppValidationError("usage recalculate revert requires --expected-digest")
    if all_runs or offset:
        raise AppValidationError("usage recalculate --revert cannot take --all or --offset")
    return UsageRecalculateRequest(
        mode="revert",
        scope="all",
        batch_size=batch_size,
        max_attempts=max_attempts,
        expected_digest=expected_digest,
        revert_revision=revert,
    )


def run_usage_recalculate(
    request: UsageRecalculateRequest,
    *,
    db_path: Path | None = None,
    artifact_root: Path | None = None,
    barrier: str | None = None,
) -> RecalculateReceipt | PublicationReceipt:
    """Preview without writing, or publish, resume, and revert an approved proposal."""

    if request.mode != "check":
        from ai_dev_loop.scheduler.application.usage_publication import run_usage_publication

        return run_usage_publication(
            request,
            db_path=db_path,
            artifact_root=artifact_root,
            barrier=barrier,
        )
    database = db_path or default_engine_db_path()
    if not database.is_file():
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.NOT_FOUND,
            "scheduler database not found",
        )
    physical = database.resolve()
    wal = Path(str(physical) + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.VALIDATION,
            "scheduler database has an uncheckpointed WAL; checkpoint before preview",
        )
    store = SqliteSchedulerStore.open_readonly(database, immutable=True)
    artifacts = ReadOnlyProtectedArtifactStore(artifact_root or default_artifact_root())
    with store.begin_read() as conn:
        return _evaluate(store, conn, artifacts, request)


def evaluate_usage_recalculate(
    store: SqliteSchedulerStore,
    artifacts: ReadOnlyProtectedArtifactStore,
    request: UsageRecalculateRequest,
) -> RecalculateReceipt:
    """Reusable evaluator for a later publication pass. Read-only."""

    with store.begin_read() as conn:
        return _evaluate(store, conn, artifacts, request)


def render_recalculate_report(
    receipt: RecalculateReceipt | PublicationReceipt, *, output: str
) -> str:
    payload = receipt.model_dump(mode="json")
    if output == "json":
        return json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if isinstance(receipt, PublicationReceipt):
        return (
            f"usage recalculate {receipt.mode} scope={receipt.scope} "
            f"job_status={receipt.job_status} published={str(receipt.published).lower()}\n"
            f"job_id={receipt.job_id or '-'}\n"
            f"revision_id={receipt.revision_id or '-'}\n"
            f"previous_revision_id={receipt.previous_revision_id or '-'}\n"
            f"proposal_digest={receipt.proposal_digest}\n"
            f"input_digest={receipt.input_digest}\n"
            f"base_revision={receipt.base_revision}\n"
            f"attempt_set_digest={receipt.attempt_set_digest}\n"
            f"original_known_total={receipt.original_known_total}\n"
            f"corrected_known_total={receipt.corrected_known_total}\n"
            f"diagnostics={','.join(receipt.diagnostics) or '-'}\n"
        )
    summary = receipt.summary
    lines = [
        (
            f"usage recalculate {receipt.mode} scope={receipt.scope} "
            f"fitness={receipt.fitness} complete={str(receipt.inventory_complete).lower()}"
        ),
        (
            f"algorithm={receipt.algorithm_version} schema={receipt.base_schema_version} "
            f"fit_to_publish={str(receipt.fit_to_publish).lower()}"
        ),
        f"input_digest={receipt.input_digest}",
        f"proposal_digest={receipt.proposal_digest}",
        f"base_revision={receipt.base_revision}",
        (
            f"projects={summary.projects} runs={summary.runs} sequences={summary.sequences} "
            f"lineages={summary.lineages} attempts={summary.attempts} publishers={summary.publishers} "
            f"idle_runs={summary.idle_runs}"
        ),
        (
            f"active={summary.active} non_inference={summary.non_inference} "
            f"not_applicable={summary.not_applicable} unknown={summary.unknown} "
            f"partial={summary.partial} known={summary.known} debt={summary.debt} "
            f"conflict={summary.conflict} unverified_candidate={summary.unverified_candidate}"
        ),
        (
            f"original_known_total={_show(summary.original_known_total)} "
            f"corrected_known_total={_show(summary.corrected_known_total)} "
            f"excluded_total={_show(summary.excluded_total)} pending={summary.pending}"
        ),
        "corrected_by_role=" + _pairs(summary.corrected_by_role),
        "corrected_by_model=" + _pairs(summary.corrected_by_model),
        "corrected_by_lineage=" + _pairs(summary.corrected_by_lineage),
        (
            f"page_offset={receipt.page_offset} page_size={receipt.page_size} "
            f"page_count={receipt.page_count}"
        ),
    ]
    if receipt.idle_run_ids:
        lines.append("idle_runs=" + ",".join(receipt.idle_run_ids))
    if receipt.publisher_keys:
        lines.append("publishers=" + ",".join(receipt.publisher_keys))
    if receipt.diagnostics:
        lines.append("diagnostics=" + ",".join(receipt.diagnostics))
    if receipt.exclusions:
        lines.append("exclusions=" + ",".join(receipt.exclusions))
    for item in receipt.attempts:
        lines.append(
            "attempt "
            f"run={item.run_id} id={item.attempt_id} class={item.classification} "
            f"project={item.project_name or '-'} sequence={item.sequence_id or '-'} "
            f"lineage={item.lineage_root or '-'} provider={item.provider or '-'} "
            f"role={item.role or '-'} stage={item.stage or '-'} "
            f"model={item.configured_model or '-'} "
            f"publisher={item.publisher_attempt_id or '-'} "
            f"effect={item.effect_kind or '-'} "
            f"original={_amount_text(item.original)} "
            f"observed={_amount_text(item.observed_cumulative)} "
            f"corrected={_amount_text(item.corrected)} "
            f"excluded={_amount_text(item.excluded)} "
            + (
                f"proven={_amount_text(item.proven)} recovered={_amount_text(item.recovered)} "
                if item.proven is not None or item.recovered is not None
                else ""
            )
            + f"correctable={str(item.correctable).lower()} "
            f"missing={','.join(item.missing_evidence) or '-'} "
            f"causes={','.join(item.exclusion_causes) or '-'} "
            f"diagnostics={','.join(item.diagnostics) or '-'}"
        )
    return "\n".join(lines) + "\n"


def _evaluate(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    artifacts: ReadOnlyProtectedArtifactStore,
    request: UsageRecalculateRequest,
) -> RecalculateReceipt:
    schema = store._user_version(conn)
    diagnostics: list[str] = []
    if schema < USAGE_STATISTICS_SCHEMA_VERSION:
        diagnostics.append("usage_statistics_schema_required")
    supports_facts = store.schema_supports_usage_statistics(conn)
    modern = schema >= CODEX_USAGE_SCHEMA_VERSION and store.schema_has_table(
        conn, "scheduler_codex_usage_active"
    )
    runs = _load_runs(conn)
    sequences = _load_sequences(conn)
    lineages = _lineage_roots(conn, tuple(runs))
    drafts: list[_Draft] = []
    publisher_keys: list[str] = []
    truncated = False
    technical = False
    visited = 0
    attempt_counts = _attempt_counts(conn, tuple(runs))
    remaining = request.max_attempts
    if any(meta.get("corrupt") for meta in runs.values()):
        diagnostics.append("run_checkpoint_corrupt")
    for run_id, meta in runs.items():
        if remaining <= 0:
            if attempt_counts.get(run_id, 0) > 0:
                truncated = True
                diagnostics.append("inventory_truncated")
            continue
        rows = conn.execute(
            """
            SELECT attempt.*, effect.effect_kind, effect.effect_payload,
                   attempt.rowid AS attempt_rowid
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE attempt.run_id = ?
            ORDER BY attempt.rowid
            LIMIT ?
            """,
            (run_id, remaining + 1),
        ).fetchall()
        if len(rows) > remaining:
            truncated = True
            diagnostics.append("inventory_truncated")
            rows = rows[:remaining]
        for row in rows:
            visited += 1
            remaining -= 1
            try:
                draft, publisher_key = _classify_row(
                    store,
                    conn,
                    artifacts,
                    row,
                    meta=meta,
                    lineage_root=lineages.get(run_id, run_id),
                    supports_facts=supports_facts,
                    modern=modern,
                    recover_rollouts=request.include_codex_rollouts,
                )
            except (OSError, sqlite3.Error, ValueError, TypeError, KeyError):
                technical = True
                diagnostics.append("inventory_read_error")
                draft = _Draft(
                    run_id=str(row["run_id"]),
                    attempt_id=str(row["attempt_id"]),
                    project_name=cast(str | None, meta.get("project_name")),
                    sequence_id=cast(str | None, meta.get("sequence_id")),
                    lineage_root=lineages.get(run_id, run_id),
                    provider=None,
                    role=None,
                    stage=None,
                    configured_model=None,
                    classification="unknown",
                    original=empty_amount(),
                    observed_cumulative=empty_amount(),
                    corrected=empty_amount(),
                    excluded=empty_amount(),
                    exclusion_causes=[],
                    missing_evidence=["attempt_evidence_unavailable"],
                    diagnostics=["inventory_read_error"],
                    source_digests=[],
                    prefix_digests=[],
                    correctable=False,
                    technical_error=True,
                    effect_kind=str(row["effect_kind"]),
                )
                publisher_key = None
            if meta.get("corrupt"):
                draft.checkpoint_corrupt = True
                draft.classification = "conflict"
                draft.diagnostics.append("run_checkpoint_corrupt")
                draft.exclusion_causes.append("integrity_conflict")
            drafts.append(draft)
            if publisher_key:
                publisher_keys.append(publisher_key)
            if draft.technical_error:
                technical = True
                diagnostics.append("inventory_read_error")
        if truncated and remaining <= 0:
            break
    recovery_cache = RecoveryCache()
    proven_map: dict[str, UsageAmount] = {}
    origin_claims = _origin_claims(
        conn,
        runs,
        lineages,
        {item.session for item in drafts if item.session},
    )
    if request.include_codex_rollouts:
        baseline = copy.deepcopy(drafts)
        _apply_codex_session_deltas(baseline, origin_claims, recover_rollouts=True)
        proven_map = {
            item.attempt_id: (
                item.corrected if item.classification in {"known", "partial"} else empty_amount()
            )
            for item in baseline
            if item.provider == "codex" and item.inference
        }
        _revalidate_frozen_codex_evidence(drafts, conn)
        recovery_cache = _apply_codex_rollout_recovery(drafts, conn)
        conflict = _revalidate_frozen_codex_evidence(drafts, conn, recovery_cache)
        if conflict:
            diagnostics.append(conflict)
            for item in drafts:
                if item.recovered or item.rollout is not None:
                    item.classification = "conflict"
                    item.diagnostics.append(conflict)
                    item.exclusion_causes.append("integrity_conflict")
                    item.corrected = empty_amount()
                    item.correctable = False
    _apply_codex_session_deltas(
        drafts, origin_claims, recover_rollouts=request.include_codex_rollouts
    )
    if request.include_codex_rollouts:
        _finalize_recovered_amounts(drafts, proven_map)
    _apply_identity_session_evidence(conn, drafts)
    _apply_cursor_reconciliation(conn, artifacts, drafts)
    for item in drafts:
        if item.sdk_dependencies:
            _complete_sdk_evidence(item, artifacts)
    drafts.sort(key=lambda item: (item.run_id, item.attempt_id))
    if any(item.technical_error for item in drafts):
        technical = True
        diagnostics.append("inventory_read_error")
    idle = tuple(sorted(run_id for run_id, count in attempt_counts.items() if count == 0))
    summary = _summarize(runs, sequences, lineages, drafts, len(publisher_keys), len(idle))
    conflicts = summary.conflict > 0 or any(meta.get("corrupt") for meta in runs.values())
    incomplete = (
        truncated or technical or summary.pending > 0 or schema < USAGE_STATISTICS_SCHEMA_VERSION
    )
    if conflicts:
        fitness: Literal["ready", "incomplete", "conflict", "blocked"] = "conflict"
    elif truncated or technical:
        fitness = "blocked"
    elif incomplete:
        fitness = "incomplete"
    else:
        fitness = "ready"
    inventory_complete = not truncated and not technical
    fit_to_publish = fitness == "ready" and inventory_complete
    input_payload = _input_payload(
        schema,
        runs,
        drafts,
        sequences,
        lineages,
        idle,
        tuple(publisher_keys),
        truncated=truncated,
        technical=technical,
    )
    algorithm = (
        CODEX_ROLLOUT_RECALCULATE_VERSION
        if request.include_codex_rollouts
        else HISTORY_RECALCULATE_VERSION
    )
    if schema >= USAGE_PUBLICATION_SCHEMA_VERSION:
        input_payload["categories"] = _category_evidence(drafts)
    if request.include_codex_rollouts:
        input_payload["include_codex_rollouts"] = True
        input_payload["rollout_cuts"] = recovery_cache.opaque_cuts()
        input_payload["limits"] = {"max_attempts": request.max_attempts}
    input_digest = input_fingerprint(input_payload, algorithm)
    proposal_payload = _proposal_payload(
        drafts,
        summary,
        input_digest=input_digest,
        fitness=fitness,
        inventory_complete=inventory_complete,
        fit_to_publish=fit_to_publish,
        diagnostics=tuple(diagnostics),
    )
    if schema >= USAGE_PUBLICATION_SCHEMA_VERSION:
        proposal_payload["categories"] = _category_evidence(drafts)
    if schema >= USAGE_PUBLICATION_SCHEMA_VERSION and store.schema_has_table(
        conn, "scheduler_usage_publication_active"
    ):
        active = conn.execute(
            """
            SELECT revision_id, generation
            FROM scheduler_usage_publication_active
            WHERE scope = 'all'
            """
        ).fetchone()
        if active is None:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION,
                "usage publication selection is missing",
            )
        proposal_payload["selection"] = {
            "generation": int(active["generation"]),
            "revision_id": None if active["revision_id"] is None else str(active["revision_id"]),
        }
        if store.schema_has_table(conn, "scheduler_usage_recalculate_jobs"):
            conflict_rows = conn.execute(
                """
                SELECT job_id, proposal_digest, diagnostic_codes
                FROM scheduler_usage_recalculate_jobs
                WHERE status = 'conflict'
                ORDER BY job_id
                """
            ).fetchall()
            proposal_payload["conflicts"] = [
                {
                    "job_id": str(row["job_id"]),
                    "proposal_digest": str(row["proposal_digest"]),
                    "diagnostic_codes": str(row["diagnostic_codes"]),
                }
                for row in conflict_rows
            ]
    if request.include_codex_rollouts:
        proposal_payload["include_codex_rollouts"] = True
        proposal_payload["recovered"] = [
            {
                "attempt_id": item.attempt_id,
                "proven": None if item.proven is None else item.proven.model_dump(mode="json"),
                "recovered": None
                if item.recovered_amount is None
                else item.recovered_amount.model_dump(mode="json"),
                "prefixes": sorted(set(item.prefix_digests)),
            }
            for item in sorted(drafts, key=lambda value: (value.run_id, value.attempt_id))
        ]
    proposal_digest = proposal_fingerprint(proposal_payload, algorithm)
    page = drafts[request.offset : request.offset + request.batch_size]
    return RecalculateReceipt(
        algorithm_version=algorithm,
        base_schema_version=schema,
        base_revision=canonical_sha256(
            {
                "schema": schema,
                "runs": [
                    {"run_id": run_id, "version": meta["version"], "digest": meta["digest"]}
                    for run_id, meta in sorted(runs.items())
                ],
            }
        ),
        input_digest=input_digest,
        proposal_digest=proposal_digest,
        inventory_complete=inventory_complete,
        fit_to_publish=fit_to_publish,
        fitness=fitness,
        summary=summary,
        diagnostics=tuple(sorted({code for item in diagnostics if (code := public_code(item))})),
        exclusions=tuple(
            sorted(
                {
                    code
                    for item in drafts
                    for cause in item.exclusion_causes
                    if (code := public_code(cause))
                }
            )
        ),
        attempts=tuple(_freeze(item) for item in page),
        idle_run_ids=idle,
        publisher_keys=tuple(sorted(set(publisher_keys))),
        page_offset=request.offset,
        page_size=request.batch_size,
        page_count=len(page),
    )


def _classify_row(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    artifacts: ReadOnlyProtectedArtifactStore,
    row: sqlite3.Row,
    *,
    meta: Mapping[str, object],
    lineage_root: str,
    supports_facts: bool,
    modern: bool,
    recover_rollouts: bool = False,
) -> tuple[_Draft, str | None]:
    effect = str(row["effect_kind"])
    status = str(row["status"])
    draft = _Draft(
        run_id=str(row["run_id"]),
        attempt_id=str(row["attempt_id"]),
        project_name=cast(str | None, meta.get("project_name")),
        sequence_id=cast(str | None, meta.get("sequence_id")),
        lineage_root=lineage_root,
        provider=None,
        role=None,
        stage=None,
        configured_model=None,
        classification="non_inference",
        original=empty_amount(),
        observed_cumulative=empty_amount(),
        corrected=empty_amount(),
        excluded=empty_amount(),
        exclusion_causes=[],
        missing_evidence=[],
        diagnostics=[],
        source_digests=[],
        prefix_digests=[],
        correctable=False,
        causal_order=int(row["attempt_rowid"]),
        effect_kind=effect,
        dispatch_id=str(row["dispatch_id"]),
        status=status,
        bootstrap=effect in _BOOTSTRAP,
        fence=str(row["completion_fence_id"]) if row["completion_fence_id"] else None,
        envelope=authorized_digest(row["completion_envelope_sha256"]),
        launch_digest=authorized_digest(row["launch_intent_sha256"]),
        launch_at=_optional_instant(row, "launch_requested_at"),
        completed_at=_optional_instant(row, "completed_at"),
    )
    publisher_key = None
    if effect == RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND:
        source = None
        try:
            payload = json.loads(str(row["effect_payload"]))
            if isinstance(payload, dict) and isinstance(payload.get("source_attempt_id"), str):
                source = payload["source_attempt_id"]
            elif isinstance(payload, dict) and isinstance(payload.get("recovery_key"), str):
                found = conn.execute(
                    """
                    SELECT source_attempt_id FROM scheduler_cursor_sdk_reconciliations
                    WHERE recovery_key = ?
                    """,
                    (payload["recovery_key"],),
                ).fetchone()
                if found is not None:
                    source = str(found[0])
        except (json.JSONDecodeError, sqlite3.Error):
            source = None
        publisher_key = f"{draft.run_id}:{draft.attempt_id}:{source or '-'}"
        draft.publisher_attempt_id = draft.attempt_id
        if source:
            draft.extra["source_attempt_id"] = source
    if effect not in _INFERENCE_EFFECTS:
        if status in _ACTIVE:
            draft.classification = "active"
        return draft, publisher_key
    draft.inference = True
    provider, role, stage = _role(effect, row)
    draft.provider, draft.role, draft.stage = provider, role, stage
    if provider == "codex":
        claimed = meta.get("codex_sessions")
        if isinstance(claimed, dict) and isinstance(claimed.get(role), str):
            draft.session = claimed[role]
        raw_ids = meta.get("codex_session_ids")
        if isinstance(raw_ids, dict) and isinstance(raw_ids.get(role), str):
            draft.extra["session_id"] = raw_ids[role]
        try:
            draft.previous_attempt_id = predecessor(conn, draft.attempt_id)
        except sqlite3.Error:
            draft.previous_attempt_id = None
    if status in _ACTIVE or status not in _TERMINAL:
        draft.classification = "active"
        draft.missing_evidence.append("attempt_not_terminal")
        return draft, publisher_key
    fact = None
    payload = None
    observations: tuple[UsageObservationV1, ...] = ()
    legacy = bool(
        modern
        and store.schema_has_table(conn, "scheduler_codex_usage_legacy")
        and historical(conn, draft.attempt_id)
    )
    if supports_facts:
        try:
            fact = store.get_usage_attempt_fact(conn, draft.attempt_id)
            if fact is not None:
                payload = _validated_fact_payload(fact)
                if payload.logical_attempt_id != draft.attempt_id or payload.run_id != draft.run_id:
                    raise SchedulerEngineError(
                        SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                    )
                if str(fact["source_dispatch_id"]) != draft.dispatch_id:
                    raise SchedulerEngineError(
                        SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                    )
                if (
                    payload.provider != provider
                    or payload.role != role
                    or payload.stage != stage
                    or not _status_compatible(payload, fact, row, status)
                    or not _fact_binding_ok(payload, fact, row)
                ):
                    raise SchedulerEngineError(
                        SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                    )
                observations = _validated_observations(
                    conn,
                    draft.attempt_id,
                    payload.observation_ids,
                    run_id=draft.run_id,
                    publisher_attempt_id=str(fact["publisher_attempt_id"]),
                    provider=payload.provider,
                    role=payload.role,
                    stage=payload.stage,
                    codex_fact=fact
                    if payload.provider == "codex" and modern and not legacy
                    else None,
                )
                publisher_id = str(fact["publisher_attempt_id"])
                allowed_publishers = _authenticated_fact_publishers(conn, draft.attempt_id)
                if publisher_id not in allowed_publishers:
                    raise SchedulerEngineError(
                        SchedulerEngineErrorKind.CORRUPTION,
                        "usage statistics payload is invalid",
                    )
                if payload.provider == "cursor" and not _cursor_fact_publisher_owned(
                    conn,
                    fact,
                    payload.observation_ids,
                    publisher_id,
                    draft.attempt_id,
                    payload.settlement_status,
                ):
                    raise SchedulerEngineError(
                        SchedulerEngineErrorKind.CORRUPTION,
                        "usage statistics payload is invalid",
                    )
                if publisher_id != draft.attempt_id:
                    publisher = conn.execute(
                        "SELECT * FROM scheduler_attempts WHERE attempt_id = ?",
                        (publisher_id,),
                    ).fetchone()
                    if publisher is None or str(publisher["run_id"]) != draft.run_id:
                        raise SchedulerEngineError(
                            SchedulerEngineErrorKind.CORRUPTION,
                            "usage statistics payload is invalid",
                        )
                for observation_id in payload.observation_ids:
                    observed = conn.execute(
                        """
                        SELECT binding_kind, binding_sha256, completion_fence_id,
                               publisher_attempt_id, logical_attempt_id
                        FROM scheduler_usage_observations
                        WHERE observation_id = ?
                        """,
                        (observation_id,),
                    ).fetchone()
                    if observed is None:
                        raise SchedulerEngineError(
                            SchedulerEngineErrorKind.CORRUPTION,
                            "usage statistics payload is invalid",
                        )
                    if (
                        str(observed["logical_attempt_id"]) != draft.attempt_id
                        or str(observed["publisher_attempt_id"]) not in allowed_publishers
                        or observed["binding_kind"] != fact["binding_kind"]
                        or observed["binding_sha256"] != fact["binding_sha256"]
                        or observed["completion_fence_id"] != fact["completion_fence_id"]
                    ):
                        raise SchedulerEngineError(
                            SchedulerEngineErrorKind.CORRUPTION,
                            "usage statistics payload is invalid",
                        )
                if payload.provider == "cursor":
                    parts, event_digest = _load_cursor_event_parts(conn, payload.observation_ids)
                    if parts:
                        draft.extra["cursor_events"] = parts
                    if event_digest:
                        draft.extra["cursor_event_digest"] = event_digest
                _authenticate_selected_observation_sources(
                    conn, draft, fact, payload.observation_ids
                )
                draft.publisher_attempt_id = publisher_id
                draft.fact_digest = str(fact["payload_sha256"])
                draft.binding_digest = str(fact["binding_sha256"] or "")
                draft.settlement = payload.settlement_status
        except SchedulerEngineError:
            draft.classification = "conflict"
            draft.diagnostics.append("usage_statistics_corrupt")
            draft.exclusion_causes.append("integrity_conflict")
            return draft, publisher_key
    if payload is not None:
        draft.configured_model = payload.configured_model
        draft.observations = observations
        draft.original = _amount_from_observations(
            observations, provider=provider, scope="historical" if provider == "codex" else None
        )
        draft.native_original = draft.original.total_tokens
        if observations:
            last = max(observations, key=lambda item: item.source_event_ordinal)
            if provider == "codex":
                draft.observed_cumulative = amount_from_normalized(last.normalized)
            else:
                draft.observed_cumulative = amount_from_normalized(last.normalized)
                draft.observation_native = last.native
        draft.source_digests.extend(
            digest
            for digest in (authorized_digest(item.source_artifact_sha256) for item in observations)
            if digest
        )
        source_state = _verify_committed_sources(draft, artifacts, observations)
        if source_state == "conflict":
            draft.classification = "conflict"
            draft.diagnostics.append("usage_source_digest_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            if provider == "cursor":
                _authenticate(artifacts, row, draft)
            return draft, publisher_key
        _authenticate(artifacts, row, draft)
        if draft.classification == "conflict":
            return draft, publisher_key
        if payload.settlement_status == "conflict":
            draft.classification = "conflict"
            draft.corrected = draft.original
            draft.diagnostics.extend(
                code for item in payload.diagnostic_codes if (code := public_code(item))
            )
            draft.diagnostics.append("usage_fact_conflict")
            draft.exclusion_causes.append("integrity_conflict")
            return draft, publisher_key
        if payload.coverage == "not_applicable":
            draft.classification = "not_applicable"
            return draft, publisher_key
        if modern and provider == "codex" and not legacy and fact is not None:
            try:
                selection = _validated_codex_selection(conn, row, fact, payload, observations)
            except SchedulerEngineError:
                draft.classification = "conflict"
                draft.diagnostics.append("usage_statistics_corrupt")
                draft.exclusion_causes.append("integrity_conflict")
                return draft, publisher_key
            if selection is not None:
                _apply_selection(draft, selection, payload)
                _recompute_codex_original(draft)
                if payload.settlement_status in {"pending", "debt"}:
                    draft.classification = "debt"
                    draft.missing_evidence.append(payload.settlement_status)
                    draft.diagnostics.extend(
                        code for item in payload.diagnostic_codes if (code := public_code(item))
                    )
                if recover_rollouts:
                    _attach_stored_rollout_diagnostic(draft, artifacts, row)
                    _enrich_codex_recovery_metadata(draft, artifacts, conn, row, observations)
                return draft, publisher_key
        if payload.coverage == "complete" and draft.original.total_tokens is not None:
            draft.observed_cumulative = draft.original
            if provider != "codex":
                draft.classification = "known"
                draft.corrected = draft.original
        elif payload.coverage == "partial":
            draft.classification = "partial"
            if provider != "codex":
                draft.corrected = draft.original
        elif payload.coverage == "unknown":
            draft.classification = "unknown"
        draft.diagnostics.extend(
            code
            for item in payload.diagnostic_codes
            if (code := public_code(item)) and code not in draft.diagnostics
        )
        if payload.settlement_status in {"pending", "debt"}:
            draft.classification = "debt"
            draft.missing_evidence.append(payload.settlement_status)
            draft.diagnostics.extend(
                code for item in payload.diagnostic_codes if (code := public_code(item))
            )
        if provider == "codex":
            _enrich_codex_from_sources(
                draft, artifacts, conn, row, observations, recover_rollouts=recover_rollouts
            )
            _recompute_codex_original(draft)
        elif provider == "cursor":
            _enrich_cursor_from_sources(draft, artifacts, row)
        return draft, publisher_key
    if provider == "codex":
        _enrich_codex_from_sources(
            draft, artifacts, conn, row, (), recover_rollouts=recover_rollouts
        )
        _recompute_codex_original(draft)
    else:
        _enrich_cursor_from_sources(draft, artifacts, row)
    if draft.classification == "non_inference":
        draft.classification = "unknown"
        draft.missing_evidence.append("usage_fact_absent")
    return draft, publisher_key


def _apply_selection(
    draft: _Draft,
    selection: tuple[CodexBoundary, CodexRevision],
    payload: UsageFactPayloadV1,
) -> None:
    bound, revision = selection
    draft.session = bound.session_key
    draft.endpoint = bound.value
    draft.observed_cumulative = amount_from_native_codex(bound.value)
    draft.revision_digest = revision.digest()
    draft.boundary_digest = bound.digest()
    draft.from_selection = True
    draft.bound = bound
    draft.revision = revision
    draft.previous_attempt_id = bound.previous_attempt_id
    draft.source_digest = bound.source_digest
    draft.scope = bound.scope
    draft.closed = bound.closed
    draft.diagnostic = bound.diagnostic
    draft.scope = bound.scope
    draft.closed = bound.closed
    if bound.rollout is not None:
        draft.prefix_digests.append(bound.rollout.prefix.sha256)
        draft.rollout = bound.rollout
        draft.extra["original_rollout"] = bound.rollout
    if revision.contribution is not None:
        draft.corrected = amount_from_normalized(revision.contribution.normalized)
        draft.classification = "known" if revision.coverage == "complete" else "partial"
        draft.correctable = True
        if (
            draft.original.total_tokens is not None
            and draft.corrected.total_tokens is not None
            and draft.original.total_tokens > draft.corrected.total_tokens
        ):
            draft.excluded = UsageAmount(
                total_tokens=draft.original.total_tokens - draft.corrected.total_tokens,
                input_tokens=None,
                output_tokens=None,
                cache_read=None,
                cache_write=None,
            )
            draft.exclusion_causes.append("codex_historical_cumulative_overlap")
    else:
        draft.classification = "unknown"
        draft.corrected = empty_amount()
        draft.correctable = False
        if draft.original.total_tokens is not None:
            draft.excluded = draft.original
        if revision.diagnostic:
            draft.exclusion_causes.append(revision.diagnostic)
    if revision.diagnostic:
        code = public_code(revision.diagnostic)
        if code:
            draft.diagnostics.append(code)
    del payload


def _codex_session_id(
    invocation: dict[str, object], outcome: dict[str, object], *, reviewer: bool, bootstrap: bool
) -> str | None:
    sid = outcome.get(
        ("bootstrap_session_id" if bootstrap else "resume_session_id") if reviewer else "session_id"
    )
    if isinstance(sid, str) and sid.strip():
        return sid
    expected = invocation.get("reviewer_session_id" if reviewer else "session_id")
    return expected if isinstance(expected, str) and expected.strip() else None


def _recompute_codex_original(draft: _Draft) -> None:
    if draft.provider != "codex" or not draft.observations:
        return
    # Original amounts follow stored observations, not reconstructed scope.
    draft.original = _amount_from_observations(
        draft.observations, provider="codex", scope="historical"
    )
    draft.native_original = draft.original.total_tokens
    if draft.scope == "turn":
        draft.observed_cumulative = _amount_from_observations(
            draft.observations, provider="codex", scope="turn"
        )
    elif draft.observations:
        last = max(draft.observations, key=lambda item: item.source_event_ordinal)
        draft.observed_cumulative = amount_from_normalized(last.normalized)


def _enrich_codex_recovery_metadata(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    observations: tuple[UsageObservationV1, ...],
) -> None:
    """Load authenticated recovery metadata without rewriting a selected original."""
    del observations
    outcome, invocation = _authenticate(artifacts, row, draft)
    if outcome is None or invocation is None:
        draft.extra["session_authenticated"] = False
        return
    draft.configured_model = draft.configured_model or configured_model_from_invocation(
        "codex", draft.role or "reviewer", invocation
    )
    key = authenticated_key(invocation, outcome, reviewer=draft.role == "reviewer")
    session = _codex_session_id(
        invocation, outcome, reviewer=draft.role == "reviewer", bootstrap=draft.bootstrap
    )
    if isinstance(session, str) and session:
        draft.extra["session_id"] = session
        expected = _opaque_session_key(draft.session) if draft.session else key
        if key and expected == key and session_key(session) == key:
            draft.extra["session_authenticated"] = True
            if draft.session is None:
                draft.session = key
        else:
            draft.extra["session_authenticated"] = False
    path = relative_source_path(outcome.get("events_path"))
    digest = authorized_digest(outcome.get("events_sha256"))
    if path and digest:
        data, state = _read_source(artifacts, draft, path, digest)
        if data is not None and state != "conflict":
            try:
                inspected = inspect_codex_jsonl(data.decode("utf-8"), session)
            except UnicodeDecodeError:
                _bind_launch_prefix(draft, invocation)
                return
            _bind_stdout_identity(draft, inspected)
    _bind_launch_prefix(draft, invocation)
    del conn


def _sqlite_identity_ok(conn: sqlite3.Connection, draft: _Draft) -> bool:
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "scheduler_codex_usage_identities" not in tables:
        return True
    identity = conn.execute(
        """
        SELECT session_key FROM scheduler_codex_usage_identities
        WHERE attempt_id = ?
        """,
        (draft.attempt_id,),
    ).fetchone()
    if identity is None:
        return True
    expected = _opaque_session_key(draft.session)
    return expected is not None and expected == str(identity[0])


def _enrich_codex_from_sources(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    observations: tuple[UsageObservationV1, ...],
    *,
    recover_rollouts: bool = False,
) -> None:
    del conn
    outcome, invocation = _authenticate(artifacts, row, draft)
    if outcome is None:
        if not observations:
            draft.missing_evidence.append("codex_outcome_unavailable")
        return
    if invocation is None:
        draft.missing_evidence.append("codex_invocation_unavailable")
        return
    draft.configured_model = draft.configured_model or configured_model_from_invocation(
        "codex", draft.role or "reviewer", invocation
    )
    if _proven_no_session_quota(draft, invocation, outcome, observations):
        draft.session = None
        draft.endpoint = None
        draft.closed = False
        draft.diagnostic = "codex_no_session_quota"
        draft.correctable = False
        return
    key = authenticated_key(invocation, outcome, reviewer=draft.role == "reviewer")
    if key and outcome.get("usage_session_key") not in {None, key}:
        draft.classification = "conflict"
        draft.diagnostics.append("codex_session_mismatch")
        draft.exclusion_causes.append("integrity_conflict")
        return
    if key is None or outcome.get("usage_session_key") not in {None, key}:
        draft.session = None
        draft.diagnostic = "codex_session_unverified"
        draft.missing_evidence.append("codex_session_unverified")
        key = None
    else:
        draft.session = key
    thread = outcome.get("thread_id")
    session = _codex_session_id(
        invocation, outcome, reviewer=draft.role == "reviewer", bootstrap=draft.bootstrap
    )
    if isinstance(session, str) and session:
        draft.extra["session_id"] = session
        if key and session_key(session) == key:
            draft.extra["session_authenticated"] = True
    if (
        isinstance(thread, str)
        and isinstance(session, str)
        and thread
        and session
        and thread != session
    ):
        draft.classification = "conflict"
        draft.diagnostics.append("codex_thread_mismatch")
        draft.exclusion_causes.append("integrity_conflict")
        return
    declared = outcome.get("usage_counter_scope")
    if declared == "turn":
        draft.scope = "turn"
    elif declared in {"session", None}:
        draft.scope = "session"
    else:
        draft.scope = "unverified"
    path = relative_source_path(outcome.get("events_path"))
    digest = authorized_digest(outcome.get("events_sha256"))
    if outcome.get("events_path") and path is None:
        draft.classification = "conflict"
        draft.diagnostics.append("codex_source_uncontained")
        draft.exclusion_causes.append("integrity_conflict")
        return
    if path and not digest:
        draft.missing_evidence.append("codex_events_digest_absent")
        draft.endpoint = None
        draft.closed = False
        if draft.original.total_tokens is None:
            draft.classification = "unverified_candidate"
            draft.exclusion_causes.append("unverified_candidate")
            draft.corrected = empty_amount()
        else:
            draft.diagnostics.append("codex_events_digest_absent")
            draft.corrected = empty_amount()
            draft.excluded = draft.original
            draft.classification = "unverified_candidate"
            draft.exclusion_causes.append("unverified_candidate")
        draft.correctable = False
        return
    parsed: list[tuple[int, ProviderNativeUsage, NormalizedUsage]] = []
    jsonl_ok = True
    if path and digest:
        data, state = _read_source(artifacts, draft, path, digest)
        if state == "conflict":
            return
        if data is None:
            if draft.original.total_tokens is None:
                draft.missing_evidence.append("codex_source_unavailable")
            jsonl_ok = False
        else:
            try:
                inspected = inspect_codex_jsonl(data.decode("utf-8"), session)
            except UnicodeDecodeError:
                draft.classification = "conflict"
                draft.diagnostics.append("codex_source_malformed")
                draft.exclusion_causes.append("integrity_conflict")
                return
            parsed = inspected.parsed
            draft.source_digests.append(digest)
            draft.source_digest = digest
            draft.ordinal = inspected.ordinal
            if recover_rollouts:
                _bind_stdout_identity(draft, inspected)
            if not inspected.identity_ok:
                jsonl_ok = False
                draft.session = None
                key = None
                draft.diagnostic = "codex_session_unverified"
                draft.missing_evidence.append("codex_session_unverified")
            jsonl_unverified = inspected.mixed_scopes or "unverified" in inspected.scopes
            if parsed and (draft.scope == "unverified" or jsonl_unverified):
                draft.scope = "unverified"
                draft.diagnostic = "codex_scope_unverified"
            elif declared is None and len(inspected.scopes) == 1:
                jsonl_scope = next(iter(inspected.scopes))
                if jsonl_scope in {"session", "turn"}:
                    draft.scope = jsonl_scope  # type: ignore[assignment]
            elif declared in {"session", "turn"} and len(inspected.scopes) == 1:
                jsonl_scope = next(iter(inspected.scopes))
                if jsonl_scope != declared:
                    draft.scope = "unverified"
                    draft.diagnostic = "codex_scope_unverified"
            stream_complete = _stdout_complete(outcome) and not inspected.truncated_tail
            if parsed and jsonl_ok and draft.scope in {"session", "turn"}:
                try:
                    natives = [item[1] for item in parsed]
                    if draft.scope == "session":
                        endpoint(natives, "session")
                    draft.endpoint = (
                        natives[-1] if draft.scope != "turn" else endpoint(natives, "turn")
                    )
                    draft.first_snapshot = (
                        natives[0] if draft.scope == "session" and len(natives) > 1 else None
                    )
                    draft.observed_cumulative = amount_from_native_codex(
                        natives[-1] if draft.scope != "turn" else draft.endpoint
                    )
                except ValueError:
                    draft.diagnostic = "codex_counter_discontinuity"
                    draft.endpoint = None
                    draft.closed = False
                if draft.original.total_tokens is None and draft.endpoint is not None:
                    if draft.scope == "turn":
                        total = 0
                        for item in parsed:
                            total += item[2].total_tokens
                        draft.original = UsageAmount(
                            total_tokens=total,
                            input_tokens=None,
                            output_tokens=None,
                            cache_read=None,
                            cache_write=None,
                        )
                    elif draft.scope == "session":
                        draft.original = draft.observed_cumulative
                    else:
                        total = 0
                        for item in parsed:
                            total += item[2].total_tokens
                        draft.original = UsageAmount(
                            total_tokens=total,
                            input_tokens=None,
                            output_tokens=None,
                            cache_read=None,
                            cache_write=None,
                        )
                    draft.native_original = draft.original.total_tokens
                if not stream_complete or inspected.ordinal != len(parsed):
                    draft.classification = "partial"
                    draft.diagnostics.append("codex_historical_partial")
                    draft.closed = False
                else:
                    draft.closed = draft.endpoint is not None
    rollout_error = outcome.get("usage_rollout_error")
    if (
        key
        and draft.scope != "turn"
        and rollout_error
        in ("codex_rollout_global_gap", "codex_rollout_attribution_gap", "codex_rollout_conflict")
    ):
        draft.endpoint = None
        draft.closed = False
        draft.diagnostic = str(rollout_error)
        draft.missing_evidence.append(str(rollout_error))
        draft.corrected = empty_amount()
    elif (
        not parsed and key and rollout_error in ("codex_rollout_budget", "codex_rollout_unverified")
    ):
        draft.diagnostic = str(rollout_error)
        draft.missing_evidence.append(str(rollout_error))
    if draft.endpoint is None and draft.diagnostic is None and not parsed:
        draft.diagnostic = "codex_missing_boundary"
    if (
        key
        and outcome.get("usage_rollout")
        and draft.scope != "turn"
        and draft.diagnostic in {None, "codex_missing_boundary"}
    ):
        if draft.endpoint is None:
            _apply_stored_rollout(draft, invocation, outcome)
        else:
            _agree_rollout_stdout(draft, invocation, outcome)
        if draft.rollout is not None:
            draft.scope = "session"
            if draft.diagnostic in {None, "codex_missing_boundary"}:
                draft.diagnostic = None
    if draft.endpoint is not None and draft.rollout is None and draft.scope == "session":
        base = outcome.get("usage_rollout_base") or invocation.get("usage_prefix_base")
        if not draft.bootstrap and invocation.get("usage_prefix_gap"):
            draft.endpoint = None
            draft.closed = False
            draft.diagnostic = "codex_rollout_attribution_gap"
            draft.missing_evidence.append("codex_rollout_attribution_gap")
        elif not draft.bootstrap and base:
            try:
                draft.fallback_base = ProviderNativeUsage.model_validate(base)
            except Exception:
                draft.endpoint = None
                draft.diagnostic = "codex_rollout_attribution_gap"
        if draft.endpoint is not None and outcome.get("usage_fallback_task"):
            try:
                task = RolloutClosure.model_validate(outcome["usage_fallback_task"])
                prior = task.prior.model_dump() if task.prior else None
                if prior != invocation.get("usage_prefix"):
                    raise ValueError("unbound fallback task")
                draft.fallback_task = task
            except Exception:
                draft.classification = "conflict"
                draft.diagnostics.append("codex_rollout_unbound")
                draft.exclusion_causes.append("integrity_conflict")
                return
    if draft.endpoint is not None and draft.session:
        draft.correctable = True
    _bind_launch_prefix(draft, invocation)


def _bind_stdout_identity(draft: _Draft, inspected: object) -> None:
    conflict = bool(getattr(inspected, "turn_conflict", False))
    turn_id = getattr(inspected, "turn_id", None)
    if conflict:
        draft.stdout_ambiguous = True
        draft.stdout_turn = None
        return
    if isinstance(turn_id, str) and turn_id:
        draft.stdout_turn = turn_id


def _bind_launch_prefix(draft: _Draft, invocation: dict[str, object]) -> None:
    raw = invocation.get("usage_prefix")
    if raw is None:
        return
    try:
        draft.launch_prefix = RolloutPrefix.model_validate(raw)
    except Exception:
        draft.classification = "conflict"
        draft.diagnostics.append("codex_rollout_unbound")
        draft.exclusion_causes.append("integrity_conflict")
        draft.correctable = False


def _register_sdk_dependencies(
    draft: _Draft,
    invocation: dict[str, object],
    outcome: dict[str, object],
) -> bool:
    """Keep independent bindings from authenticated results, never observation contents."""
    if invocation.get("effect_kind") == RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND:
        if (
            invocation.get("run_id") != draft.run_id
            or invocation.get("source_attempt_id") != draft.attempt_id
            or invocation.get("source_dispatch_id") != draft.dispatch_id
        ):
            return False
        journal_path = invocation.get("source_journal_path")
        journal_digest = authorized_digest(invocation.get("source_journal_sha256"))
        record_path = relative_source_path(outcome.get("reconciliation_record_path"))
        record_digest = authorized_digest(outcome.get("reconciliation_record_sha256"))
        if record_path and record_digest:
            draft.sdk_dependencies.add((record_path, record_digest, _RECONCILIATION_RECORD_LIMIT))
    else:
        if (outcome.get("runtime") or invocation.get("runtime")) != "sdk-local":
            return False
        journal_path = outcome.get("journal_path")
        journal_digest = authorized_digest(outcome.get("journal_sha256"))

    journal = cursor_sdk_attempt_journal_rel(draft.attempt_id)
    if journal_path == journal and journal_digest:
        draft.sdk_dependencies.add((journal, journal_digest, _SOURCE_LIMIT))
    metadata = relative_source_path(outcome.get("metadata_path"))
    digest = authorized_digest(outcome.get("metadata_sha256"))
    if metadata and digest:
        draft.sdk_dependencies.add((metadata, digest, _SOURCE_LIMIT))
    bindings = outcome.get("usage_observations")
    if isinstance(bindings, list):
        for binding in bindings:
            if not isinstance(binding, dict):
                continue
            path = relative_source_path(binding.get("path"))
            digest = authorized_digest(binding.get("sha256"))
            if path and digest:
                draft.sdk_dependencies.add((path, digest, MAX_USAGE_OBSERVATION_BYTES))
    return True


def _complete_sdk_evidence(draft: _Draft, artifacts: ReadOnlyProtectedArtifactStore) -> None:
    """Finish the receipt after attribution stops, without accepting more usage."""
    checked = {(path, expected) for path, expected, _, _ in draft.artifact_evidence}
    for path, digest, limit in sorted(draft.sdk_dependencies):
        if (path, digest) in checked:
            continue
        # Candidate observation checks already captured the live bytes or absence.
        if limit == MAX_USAGE_OBSERVATION_BYTES and (path, "") in checked:
            continue
        _, state = _read_preview_artifact(artifacts, draft, path, digest, limit=limit)
        if state == "technical":
            draft.technical_error = True
            draft.diagnostics.append("usage_source_read_error")
        elif state == "conflict":
            draft.classification = "conflict"
            draft.exclusion_causes.append("integrity_conflict")


def _enrich_cursor_from_sources(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    row: sqlite3.Row,
) -> None:
    outcome, invocation = _authenticate(artifacts, row, draft)
    if invocation is not None:
        draft.configured_model = draft.configured_model or configured_model_from_invocation(
            "cursor", "implementer", invocation
        )
    if outcome is None:
        if draft.original.total_tokens is None:
            draft.missing_evidence.append("cursor_outcome_unavailable")
        return
    if invocation is not None and _direct_cursor_unsent(draft, artifacts, invocation, outcome):
        return
    if unsent_preflight(outcome):
        draft.classification = "not_applicable"
        draft.corrected = empty_amount()
        return
    runtime = outcome.get("runtime") or (None if invocation is None else invocation.get("runtime"))
    raw, state = _cursor_usage_payload(draft, artifacts, outcome)
    if state == "conflict":
        return
    if draft.classification == "unverified_candidate" and raw is None:
        draft.corrected = empty_amount()
        draft.correctable = False
        return
    cli = detect_cursor_cli_usage(raw) if raw is not None else None
    if cli is None and isinstance(raw, str):
        cli = parse_cursor_cli_jsonl(raw)
    if cli is not None:
        draft.diagnostics.append("cursor_cli_cache_semantics_unproven")
        draft.observed_cumulative = UsageAmount(
            total_tokens=None,
            input_tokens=cli["inputTokens"],
            output_tokens=cli["outputTokens"],
            cache_read=cli["cacheReadTokens"],
            cache_write=cli["cacheWriteTokens"],
        )
        if draft.original.total_tokens is not None:
            return
        draft.classification = "unverified_candidate"
        draft.exclusion_causes.append("cursor_cli_cache_semantics_unproven")
        draft.corrected = empty_amount()
        draft.correctable = False
        return
    sdk = None
    if runtime != "sdk-local":
        sdk = detect_cursor_sdk_usage(raw) if raw is not None and not isinstance(raw, str) else None
        if sdk is None and isinstance(raw, dict):
            sdk = detect_cursor_sdk_usage(raw.get("usage"))
    if runtime == "sdk-local" and invocation is not None:
        if draft.observations:
            if not _authenticate_committed_observation_files(draft, artifacts, outcome):
                return
            try:
                for observation in draft.observations:
                    if observation.publisher_attempt_id != draft.attempt_id:
                        continue
                    source, source_state = _read_source(
                        artifacts,
                        draft,
                        observation.source_artifact_path,
                        observation.source_artifact_sha256,
                    )
                    if source is None:
                        if not _verify_available_journal(draft, artifacts, outcome):
                            return
                        if source_state == "absent" and draft.original.total_tokens is not None:
                            draft.diagnostics.append("usage_source_absent_kept_verified")
                            continue
                        if source_state == "technical":
                            return
                        return
                    digest = _observation_artifact_digest(outcome, observation, artifacts, draft)
                    if digest is None:
                        if not _verify_available_journal(draft, artifacts, outcome):
                            return
                        if draft.original.total_tokens is not None:
                            draft.diagnostics.append("usage_source_absent_kept_verified")
                            continue
                        raise ValueError("SDK observation digest missing")
                    expected = usage_observation_rel(observation.observation_id)
                    observed, observed_state = _read_source(
                        artifacts, draft, expected, digest, limit=MAX_USAGE_OBSERVATION_BYTES
                    )
                    if observed is None:
                        if not _verify_available_journal(draft, artifacts, outcome):
                            return
                        if observed_state == "absent" and draft.original.total_tokens is not None:
                            draft.diagnostics.append("usage_source_absent_kept_verified")
                            continue
                        if observed_state == "technical":
                            return
                        raise ValueError("SDK observation artifact mismatch")
                    if not _verify_available_journal(draft, artifacts, outcome):
                        return
                    journal_rel = relative_source_path(outcome.get("journal_path"))
                    if journal_rel:
                        journal_digest = authorized_digest(outcome.get("journal_sha256"))
                        journal_state = _preview_journal(
                            artifacts, draft, journal_rel, journal_digest
                        )
                        if journal_state != "ok":
                            continue
                    verify_sdk_usage(
                        artifacts,
                        observation,
                        invocation,
                        outcome,
                        source,
                        digest,
                    )
                    metadata = json.loads(source.decode("utf-8"))
                    if isinstance(metadata, dict):
                        evidence = CursorEvidence()
                        sdk_event_parts(metadata, observation, evidence)
                        if evidence.conflict:
                            draft.classification = "conflict"
                            draft.diagnostics.append("conflicting_cursor_usage_evidence")
                            draft.exclusion_causes.append("integrity_conflict")
            except Exception as exc:
                if draft.original.total_tokens is not None and _error_kind(str(exc)) == "absent":
                    draft.diagnostics.append("usage_source_absent_kept_verified")
                else:
                    draft.classification = "conflict"
                    draft.diagnostics.append("cursor_identity_mismatch")
                    draft.exclusion_causes.append("integrity_conflict")
                    return
            inline = draft.extra.get("inline_usage") or outcome.get("usage")
            inline_sdk = detect_cursor_sdk_usage(inline) if inline is not None else None
            observed_native = draft.observation_native
            if (
                inline_sdk is not None
                and observed_native is not None
                and not _cursor_native_agrees(observed_native, inline_sdk[0])
            ):
                draft.classification = "conflict"
                draft.diagnostics.append("conflicting_cursor_usage_evidence")
                draft.exclusion_causes.append("integrity_conflict")
                return
        else:
            metadata = _cursor_metadata(draft, artifacts, outcome)
            if metadata is None:
                if not _verify_bound_observation_files(draft, artifacts, outcome):
                    return
                recovered = _recover_interrupted_cursor(draft, artifacts, invocation, outcome)
                if recovered is None:
                    return
                sdk = (recovered.native, recovered.normalized)
                if not recovered.capture_complete and draft.classification != "conflict":
                    draft.classification = "partial"
            else:
                if not _verify_bound_observation_files(draft, artifacts, outcome):
                    return
                if not _cursor_identity_ok(draft, artifacts, invocation, outcome, metadata):
                    return
                sdk = _sdk_from_authenticated_metadata(draft, metadata)
                if draft.classification == "conflict" and sdk is None:
                    return
            inline = draft.extra.get("inline_usage") or outcome.get("usage")
            inline_sdk = detect_cursor_sdk_usage(inline) if inline is not None else None
            if inline_sdk is None and isinstance(inline, dict):
                inline_sdk = detect_cursor_sdk_usage(inline.get("usage"))
            if (
                sdk is not None
                and inline_sdk is not None
                and not _cursor_native_agrees(sdk[0], inline_sdk[0])
            ):
                draft.classification = "conflict"
                draft.diagnostics.append("conflicting_cursor_usage_evidence")
                draft.exclusion_causes.append("integrity_conflict")
                if draft.original.total_tokens is None:
                    draft.original = amount_from_normalized(sdk[1])
                    draft.observed_cumulative = draft.original
                    draft.observation_native = sdk[0]
                draft.corrected = empty_amount()
                return
        if sdk is not None and draft.original.total_tokens is None:
            draft.original = amount_from_normalized(sdk[1])
            draft.corrected = draft.original
            draft.observed_cumulative = draft.original
            draft.observation_native = sdk[0]
            if draft.classification not in {"partial", "conflict"}:
                draft.classification = "known"
        elif sdk is not None:
            draft.observation_native = draft.observation_native or sdk[0]
        return
    if sdk is not None and runtime != "sdk-local":
        draft.classification = "unverified_candidate"
        draft.diagnostics.append("cursor_cli_format_unverified")
        draft.exclusion_causes.append("unverified_candidate")
        draft.corrected = empty_amount()
        return
    if draft.classification == "unverified_candidate":
        draft.corrected = empty_amount()
        draft.correctable = False
        return
    if draft.original.total_tokens is None and raw is None:
        draft.missing_evidence.append("cursor_usage_unavailable")
        draft.classification = "unknown"


def _cursor_identity_ok(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    invocation: dict[str, object],
    outcome: dict[str, object],
    raw: object,
) -> bool:
    capture = raw if isinstance(raw, dict) else {}
    native = outcome.get("native_run_id") or capture.get("native_run_id")
    if not isinstance(native, str) or not native:
        draft.missing_evidence.append("cursor_native_identity_unavailable")
        if draft.original.total_tokens is None:
            draft.classification = "unknown"
        return False
    try:
        journal_digest = outcome.get("journal_sha256")
        journal = cursor_sdk_attempt_journal_rel(draft.attempt_id)
        if outcome.get("journal_path") != journal or not isinstance(journal_digest, str):
            raise ValueError("SDK journal unbound")
        journal_state = _preview_journal(artifacts, draft, journal, journal_digest)
        if journal_state != "ok":
            return _apply_journal_state(draft, journal_state)
        records = authenticate_sdk_recovery_journal(
            resolve_run_relative_path(artifacts.run_root(draft.run_id), journal),
            expected_sha256=journal_digest,
            expected_binding={
                "attempt_id": draft.attempt_id,
                "dispatch_id": draft.dispatch_id or draft.attempt_id,
                **{
                    key: str(invocation[key])
                    for key in (
                        "agent_id",
                        "conversation_key",
                        "conversation_owner_run_id",
                        "prompt_sha256",
                    )
                },
            },
        )
        observation_digest = records[-1].get("usage_observation_sha256")
        _verify_sdk_run(
            artifacts,
            invocation,
            outcome,
            capture
            if capture.get("agent_id")
            else {**capture, "agent_id": invocation.get("agent_id"), "native_run_id": native},
            source=draft.attempt_id,
            publisher=draft.attempt_id,
            native=native,
            run=draft.run_id,
            dispatch=draft.dispatch_id or draft.attempt_id,
            observation_digest=str(observation_digest) if observation_digest else None,
        )
    except Exception as exc:
        kind = _error_kind(str(exc))
        if kind == "absent":
            return _apply_journal_state(draft, "absent")
        if kind == "technical":
            return _apply_journal_state(draft, "technical")
        if draft.original.total_tokens is None:
            draft.missing_evidence.append("cursor_identity_unverified")
            draft.classification = "unknown"
            return False
        draft.classification = "conflict"
        draft.diagnostics.append("cursor_identity_mismatch")
        draft.exclusion_causes.append("integrity_conflict")
        return False
    del records
    return True


def _cursor_metadata(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    outcome: dict[str, object],
) -> dict[str, object] | None:
    path = relative_source_path(outcome.get("metadata_path"))
    digest = authorized_digest(outcome.get("metadata_sha256"))
    if path is None or digest is None:
        draft.missing_evidence.append("cursor_metadata_unavailable")
        if draft.original.total_tokens is None:
            draft.classification = "unknown"
        return None
    data, state = _read_source(artifacts, draft, path, digest)
    if data is None:
        return None
    try:
        payload = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        draft.classification = "conflict"
        draft.diagnostics.append("cursor_metadata_malformed")
        draft.exclusion_causes.append("integrity_conflict")
        return None
    return payload if isinstance(payload, dict) else None


def _apply_cursor_reconciliation(
    conn: sqlite3.Connection,
    artifacts: ReadOnlyProtectedArtifactStore,
    drafts: list[_Draft],
) -> None:
    by_id = {item.attempt_id: item for item in drafts}
    for publisher in drafts:
        source_id = publisher.extra.get("source_attempt_id")
        if not isinstance(source_id, str):
            continue
        source = by_id.get(source_id)
        if source is None or source.provider != "cursor":
            continue
        if "usage_statistics_corrupt" in source.diagnostics:
            continue
        integrity_conflict = source.classification == "conflict" and any(
            code
            in {
                "cursor_identity_mismatch",
                "usage_source_digest_mismatch",
                "usage_source_symlink",
                "usage_source_uncontained",
            }
            for code in source.diagnostics
        )
        if not integrity_conflict and source.settlement in {"pending", "debt"}:
            source.classification = "debt"
            source.missing_evidence.append(source.settlement)
        row = conn.execute(
            """
            SELECT attempt.*, effect.effect_kind
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE attempt.attempt_id = ?
            """,
            (publisher.attempt_id,),
        ).fetchone()
        if row is None:
            continue
        outcome, invocation = _authenticate(artifacts, row, publisher)
        if outcome is None or invocation is None:
            continue
        # Register the publisher's own bindings before any early exit. A restored
        # publication can supply additional authenticated bindings later.
        bound = _register_sdk_dependencies(source, invocation, outcome)
        if integrity_conflict:
            if bound:
                _verify_pinned_observation_metadata(source, artifacts, outcome)
            continue
        journal_rel = cursor_sdk_attempt_journal_rel(source.attempt_id)
        journal_digest = authorized_digest(
            invocation.get("source_journal_sha256") or outcome.get("journal_sha256")
        )
        journal_state = _preview_journal(artifacts, source, journal_rel, journal_digest)
        if journal_state != "ok":
            restored = outcome
            if "usage_observations" not in outcome:
                try:
                    restored = restore_publication(
                        artifacts,
                        invocation,
                        outcome,
                        source=source.attempt_id,
                        dispatch=source.dispatch_id or source.attempt_id,
                        run=source.run_id,
                    )
                except Exception:
                    restored = outcome
            pinned = _pinned_publication_state(
                conn,
                artifacts,
                source,
                invocation,
                restored,
                source=source.attempt_id,
                publisher=publisher.attempt_id,
            )
            if pinned in {"conflict", "technical"}:
                continue
            if not _verify_bound_observation_files(source, artifacts, restored):
                continue
            if not _verify_pinned_observation_metadata(source, artifacts, restored):
                continue
            _apply_journal_state(source, journal_state)
            continue
        if outcome is not None and invocation is not None:
            _merge_source_checkpoint(source, artifacts, invocation, outcome, publisher.attempt_id)
        if confirmed_unsent(
            artifacts,
            invocation,
            outcome,
            source.attempt_id,
            source.dispatch_id or source.attempt_id,
        ):
            if source.classification != "conflict":
                source.classification = "not_applicable"
                source.corrected = empty_amount()
                if source.original.total_tokens is None:
                    source.original = empty_amount()
            continue
        restored = outcome
        if "usage_observations" not in outcome:
            try:
                restored = restore_publication(
                    artifacts,
                    invocation,
                    outcome,
                    source=source.attempt_id,
                    dispatch=source.dispatch_id or source.attempt_id,
                    run=source.run_id,
                )
            except Exception as exc:
                pinned = _pinned_publication_state(
                    conn,
                    artifacts,
                    source,
                    invocation,
                    outcome,
                    source=source.attempt_id,
                    publisher=publisher.attempt_id,
                )
                if pinned == "conflict":
                    continue
                if pinned == "technical":
                    continue
                kind = _error_kind(str(exc))
                if kind == "technical":
                    source.technical_error = True
                    source.diagnostics.append("usage_source_read_error")
                    continue
                if kind == "integrity":
                    source.classification = "conflict"
                    if "usage_source_digest_mismatch" not in source.diagnostics:
                        source.diagnostics.append("usage_source_digest_mismatch")
                    source.exclusion_causes.append("integrity_conflict")
                    continue
                if pinned == "absent" or kind == "absent":
                    if source.original.total_tokens is not None:
                        source.diagnostics.append("usage_source_absent_kept_verified")
                        continue
                    if source.corrected.total_tokens is not None:
                        continue
                    _apply_journal_state(source, "absent")
                    continue
                if source.corrected.total_tokens is not None:
                    continue
                source.classification = "conflict"
                source.diagnostics.append("cursor_identity_mismatch")
                source.exclusion_causes.append("integrity_conflict")
                continue
        pinned = _pinned_publication_state(
            conn,
            artifacts,
            source,
            invocation,
            restored,
            source=source.attempt_id,
            publisher=publisher.attempt_id,
        )
        if pinned == "conflict":
            continue
        if pinned == "technical":
            continue
        diagnostics = restored.get("usage_diagnostics")
        conflict_only = False
        if isinstance(diagnostics, list) and diagnostics:
            if "invalid_cursor_usage_evidence" in diagnostics and (
                "invalid_cursor_usage_evidence" not in source.diagnostics
            ):
                source.diagnostics.append("invalid_cursor_usage_evidence")
            if "conflicting_cursor_usage_evidence" in diagnostics:
                source.classification = "conflict"
                source.diagnostics.append("conflicting_cursor_usage_evidence")
                source.exclusion_causes.append("integrity_conflict")
                source.extra["cursor_usage_disqualified"] = True
                bindings = restored.get("usage_observations")
                conflict_only = not (isinstance(bindings, list) and bindings)
                if conflict_only:
                    if (
                        source.fact_digest is not None
                        and source.original.total_tokens is None
                        and source.corrected.total_tokens is None
                    ):
                        source.corrected = empty_amount()
                    continue
        raw, state = _cursor_usage_payload(publisher, artifacts, restored)
        if publisher.technical_error:
            source.technical_error = True
            source.diagnostics.append("usage_source_read_error")
        if state == "technical":
            source.technical_error = True
            source.diagnostics.append("usage_source_read_error")
            continue
        if state == "conflict":
            source.classification = "conflict"
            source.diagnostics.append("cursor_identity_mismatch")
            source.exclusion_causes.append("integrity_conflict")
            continue
        native = restored.get("native_run_id") or outcome.get("native_run_id")
        if (not isinstance(native, str) or not native) and isinstance(raw, dict):
            native = raw.get("native_run_id")
        if not isinstance(native, str) or not native:
            source.missing_evidence.append("cursor_native_identity_unavailable")
            continue
        observation = None
        observation_digest = None
        bindings = restored.get("usage_observations")
        missing_observation = False
        if isinstance(bindings, list) and bindings and isinstance(bindings[0], dict):
            digest = authorized_digest(bindings[0].get("sha256"))
            path = relative_source_path(bindings[0].get("path"))
            if digest and path:
                observation_digest = digest
                payload, obs_state = _read_source(
                    artifacts, publisher, path, digest, limit=MAX_USAGE_OBSERVATION_BYTES
                )
                if payload is None:
                    if obs_state == "absent":
                        missing_observation = True
                    elif obs_state == "technical":
                        source.technical_error = True
                        source.diagnostics.append("usage_source_read_error")
                        continue
                    else:
                        source.classification = "conflict"
                        source.diagnostics.append("usage_source_digest_mismatch")
                        source.exclusion_causes.append("integrity_conflict")
                        continue
                else:
                    try:
                        observation = UsageObservationV1.model_validate_json(payload)
                    except Exception:
                        source.classification = "conflict"
                        source.diagnostics.append("cursor_identity_mismatch")
                        source.exclusion_causes.append("integrity_conflict")
                        continue
        if missing_observation:
            if source.original.total_tokens is not None:
                source.diagnostics.append("usage_source_absent_kept_verified")
                continue
            if source.corrected.total_tokens is not None:
                continue
            recovered = _recover_interrupted_cursor(
                source, artifacts, invocation, restored, publisher=publisher.attempt_id
            )
            if recovered is None:
                if source.classification == "conflict":
                    continue
                source.missing_evidence.append("cursor_usage_unavailable")
                continue
            observation = recovered
        if (
            observation is None
            and not (isinstance(bindings, list) and bindings)
            and (
                source.corrected.total_tokens is not None
                or source.classification in {"conflict", "partial", "unknown"}
            )
        ):
            continue
        capture = raw if isinstance(raw, dict) else {}
        try:
            _verify_sdk_run(
                artifacts,
                invocation,
                restored,
                capture
                if capture.get("agent_id")
                else {
                    **capture,
                    "agent_id": invocation.get("agent_id"),
                    "native_run_id": native,
                },
                source=source.attempt_id,
                publisher=publisher.attempt_id,
                native=native,
                run=source.run_id,
                dispatch=source.dispatch_id or source.attempt_id,
                observation=observation,
                observation_digest=observation_digest,
            )
        except Exception as exc:
            kind = _error_kind(str(exc))
            if kind == "absent" and source.original.total_tokens is not None:
                source.diagnostics.append("usage_source_absent_kept_verified")
                continue
            if kind == "technical":
                source.technical_error = True
                source.diagnostics.append("usage_source_read_error")
                continue
            if kind == "absent":
                _apply_journal_state(source, "absent")
                continue
            source.classification = "conflict"
            source.diagnostics.append("cursor_identity_mismatch")
            source.exclusion_causes.append("integrity_conflict")
            continue
        metadata = capture if isinstance(capture, dict) else {}
        evidence = CursorEvidence()
        incoming: dict[str, ProviderNativeUsage] = {}
        if isinstance(metadata, dict) and "stream_usage" in metadata:
            try:
                batch = _metadata_events(metadata)
                incoming = dict(batch.parts)
                evidence.invalid = batch.invalid
                evidence.conflict = batch.conflict
            except Exception:
                evidence.invalid = True
        if observation is not None and isinstance(metadata, dict):
            try:
                sdk_event_parts(metadata, observation, evidence)
                if evidence.events:
                    incoming = dict(evidence.events)
            except Exception:
                prior_preview = source.extra.get("cursor_events")
                prior_keys = set(prior_preview) if isinstance(prior_preview, dict) else set()
                observed = set(observation.source_event_offsets)
                hashed = {canonical_sha256(item) for item in observed}
                covered = False
                if incoming:
                    try:
                        union, event_native, _normalized = cursor_event_union(
                            dict(prior_preview) if isinstance(prior_preview, dict) else {},
                            incoming,
                        )
                        covered = observation.native == event_native or cursor_extends(
                            event_native, observation.native, promote=True
                        )
                        del union
                    except ValueError:
                        covered = False
                if not covered and not (
                    incoming
                    and prior_keys
                    and (
                        observed <= prior_keys | set(incoming)
                        or hashed <= prior_keys | set(incoming)
                    )
                ):
                    evidence.conflict = True
        prior = source.extra.get("cursor_events")
        prior_parts = dict(prior) if isinstance(prior, dict) else {}
        if not prior_parts:
            prior_parts = _reconstruct_cursor_event_parts(source, artifacts)
        already_conflict = source.classification == "conflict" or bool(
            source.extra.get("cursor_usage_disqualified")
        )
        new_offsets = bool(set(incoming) - set(prior_parts))
        publisher_native = observation.native if observation is not None else None
        publisher_normalized = observation.normalized if observation is not None else None
        totals, invalid = _metadata_totals(metadata) if metadata else ([], False)
        if len(totals) > 1:
            evidence.conflict = True
        if (invalid or evidence.invalid) and (
            "invalid_cursor_usage_evidence" not in source.diagnostics
        ):
            source.diagnostics.append("invalid_cursor_usage_evidence")
        if publisher_native is None and len(totals) == 1:
            publisher_native, publisher_normalized = totals[0]
        if (
            len(totals) == 1
            and publisher_native is not None
            and not _cursor_native_agrees(totals[0][0], publisher_native)
        ):
            evidence.conflict = True
            source.classification = "conflict"
            source.diagnostics.append("conflicting_cursor_usage_evidence")
            source.exclusion_causes.append("integrity_conflict")
            source.extra["cursor_usage_disqualified"] = True
        independent = None
        if incoming or prior_parts:
            try:
                union, event_native, event_normalized = cursor_event_union(prior_parts, incoming)
                independent = (union, event_native, event_normalized)
            except ValueError:
                independent = None
                evidence.conflict = True
        if (
            incoming
            and len(totals) == 1
            and independent is not None
            and (
                not cursor_extends(independent[1], totals[0][0], promote=True)
                or not cursor_reasoning_fits(independent[0], totals[0][0])
            )
        ):
            evidence.conflict = True
        inline = restored.get("usage")
        inline_sdk = detect_cursor_sdk_usage(inline) if inline is not None else None
        if (
            publisher_native is not None
            and inline_sdk is not None
            and not _cursor_native_agrees(publisher_native, inline_sdk[0])
        ):
            evidence.conflict = True
        unknown_fact = source.fact_digest is not None and source.original.total_tokens is None
        if source.extra.get("cursor_usage_disqualified") and (
            source.fact_digest is None or unknown_fact
        ):
            if (
                independent is not None
                and source.corrected.total_tokens is None
                and not unknown_fact
            ):
                _retain_cursor_amount(
                    source,
                    independent[1],
                    independent[2],
                    publisher.attempt_id,
                    partial=True,
                )
            source.classification = "conflict"
            continue
        if already_conflict and (source.fact_digest is None or unknown_fact):
            if (evidence.invalid or invalid) and (
                "invalid_cursor_usage_evidence" not in source.diagnostics
            ):
                source.diagnostics.append("invalid_cursor_usage_evidence")
            selected = _select_cursor_publication(
                source.observation_native,
                independent,
                totals,
                invalid=invalid,
                conflict=evidence.conflict or already_conflict,
            )
            if evidence.conflict:
                source.diagnostics.append("conflicting_cursor_usage_evidence")
                source.exclusion_causes.append("integrity_conflict")
            if (
                selected is not None
                and not unknown_fact
                and (
                    source.corrected.total_tokens is None
                    or (
                        selected[0].total_tokens is not None
                        and source.corrected.total_tokens is not None
                        and selected[0].total_tokens >= source.corrected.total_tokens
                        and new_offsets
                        and not evidence.conflict
                    )
                )
            ):
                _retain_cursor_amount(
                    source,
                    selected[0],
                    selected[1],
                    publisher.attempt_id,
                    partial=True,
                )
            source.classification = "conflict"
            continue
        if evidence.conflict or evidence.invalid or invalid:
            if (evidence.invalid or invalid) and (
                "invalid_cursor_usage_evidence" not in source.diagnostics
            ):
                source.diagnostics.append("invalid_cursor_usage_evidence")
            if evidence.conflict:
                source.classification = "conflict"
                source.diagnostics.append("conflicting_cursor_usage_evidence")
                source.exclusion_causes.append("integrity_conflict")
            selected = _select_cursor_publication(
                source.observation_native,
                independent,
                totals,
                invalid=invalid,
                conflict=evidence.conflict,
            )
            if selected is not None and source.fact_digest is None:
                if source.corrected.total_tokens is None or (
                    selected[0].total_tokens is not None
                    and source.corrected.total_tokens is not None
                    and selected[0].total_tokens >= source.corrected.total_tokens
                    and not (
                        evidence.conflict
                        and selected[0].total_tokens != source.corrected.total_tokens
                        and len(totals) == 1
                        and totals[0][0].total_tokens != selected[0].total_tokens
                    )
                ):
                    _retain_cursor_amount(
                        source,
                        selected[0],
                        selected[1],
                        publisher.attempt_id,
                        partial=True,
                    )
            elif (
                source.corrected.total_tokens is None
                and source.original.total_tokens is None
                and len(totals) == 1
                and not evidence.conflict
            ):
                _retain_cursor_amount(
                    source, totals[0][0], totals[0][1], publisher.attempt_id, partial=True
                )
            continue
        previous_native = source.observation_native
        if previous_native is None and source.observations:
            previous_native = source.observations[-1].native
        if previous_native is not None and publisher_native is not None:
            older = source.fact_digest is not None and _cursor_publication_covered(
                publisher_native, previous_native
            )
            try:
                if older:
                    union = prior_parts
                    if incoming:
                        union, _native, _normalized = cursor_event_union(prior_parts, incoming)
                    source.extra["cursor_events"] = union
                    continue
                if publisher_native is not None and (
                    (observation is not None and observation.capture_complete)
                    or len(totals) == 1
                    or not incoming
                ):
                    union, native_usage, normalized = confirm_cursor_usage(
                        previous_native, publisher_native, prior_parts, incoming
                    )
                elif incoming:
                    union, native_usage, normalized = cursor_event_union(prior_parts, incoming)
                    if not cursor_extends(previous_native, native_usage, promote=True):
                        raise ValueError("conflicting Cursor cumulative counters")
                elif publisher_normalized is not None and cursor_extends(
                    previous_native, publisher_native, promote=True
                ):
                    union, native_usage, normalized = (
                        prior_parts,
                        publisher_native,
                        publisher_normalized,
                    )
                else:
                    raise ValueError("conflicting Cursor cumulative counters")
            except Exception:
                source.classification = "conflict"
                source.diagnostics.append("conflicting_cursor_usage_evidence")
                source.exclusion_causes.append("integrity_conflict")
                _retain_independent_cursor_conflict(
                    source,
                    independent,
                    totals,
                    publisher.attempt_id,
                    already_conflict=already_conflict,
                    new_offsets=new_offsets,
                )
                continue
            source.extra["cursor_events"] = union
            amount = amount_from_normalized(normalized)
            if source.fact_digest is None:
                _retain_cursor_amount(
                    source,
                    native_usage,
                    normalized,
                    publisher.attempt_id,
                    partial=observation is not None and not observation.capture_complete,
                )
            elif not _cursor_revision_compatible(source, native_usage, amount):
                source.classification = "conflict"
                source.diagnostics.append("conflicting_cursor_usage_evidence")
                source.exclusion_causes.append("integrity_conflict")
            continue
        selected = _select_cursor_publication(
            source.observation_native,
            independent,
            totals,
            invalid=invalid,
            conflict=evidence.conflict,
        )
        sdk = None
        partial = False
        if selected is not None:
            sdk = (selected[0], selected[1])
            partial = selected[2]
        elif publisher_native is not None and publisher_normalized is not None:
            sdk = (publisher_native, publisher_normalized)
        elif observation is not None:
            sdk = (observation.native, observation.normalized)
        if sdk is None:
            continue
        if source.fact_digest is not None and source.original.total_tokens is None:
            continue
        if source.original.total_tokens is None or (
            source.fact_digest is None
            and source.corrected.total_tokens is not None
            and sdk[0].total_tokens is not None
            and sdk[0].total_tokens > source.corrected.total_tokens
        ):
            _retain_cursor_amount(
                source,
                sdk[0],
                sdk[1],
                publisher.attempt_id,
                partial=partial
                or bool(independent is not None and not totals)
                or (observation is not None and not observation.capture_complete)
                or invalid
                or evidence.invalid,
            )
        elif not _cursor_revision_compatible(source, sdk[0], amount_from_normalized(sdk[1])):
            source.classification = "conflict"
            source.diagnostics.append("conflicting_cursor_usage_evidence")
            source.exclusion_causes.append("integrity_conflict")


def _cursor_usage_payload(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    outcome: dict[str, object],
) -> tuple[object, str]:
    usage = outcome.get("usage")
    if outcome.get("runtime") == "cli" and usage is not None:
        return usage, "ok"
    if (
        outcome.get("events_path")
        and not authorized_digest(outcome.get("events_sha256"))
        and not outcome.get("metadata_path")
    ):
        draft.missing_evidence.append("cursor_source_digest_absent")
        if draft.original.total_tokens is None:
            draft.classification = "unverified_candidate"
            draft.exclusion_causes.append("unverified_candidate")
        return None, "absent"
    pairs = (
        ("metadata_path", "metadata_sha256"),
        ("result_path", "result_sha256"),
        ("events_path", "events_sha256"),
    )
    for path_key, digest_key in pairs:
        raw_path = outcome.get(path_key)
        if not raw_path:
            continue
        path = relative_source_path(raw_path)
        digest = authorized_digest(outcome.get(digest_key))
        if path is None:
            draft.classification = "conflict"
            draft.diagnostics.append("cursor_source_uncontained")
            draft.exclusion_causes.append("integrity_conflict")
            return None, "conflict"
        if not digest:
            draft.missing_evidence.append("cursor_source_digest_absent")
            if draft.original.total_tokens is None:
                draft.classification = "unverified_candidate"
                draft.exclusion_causes.append("unverified_candidate")
            return None, "absent"
        data, state = _read_source(artifacts, draft, path, digest)
        if data is None:
            return None, state
        draft.source_digests.append(digest)
        try:
            text = data.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            draft.technical_error = True
            draft.diagnostics.append("usage_source_read_error")
            return None, "technical"
        try:
            loaded = json.loads(text)
        except json.JSONDecodeError:
            loaded = text
        if usage is not None:
            draft.extra["inline_usage"] = usage
        return loaded, "ok"
    if usage is not None:
        return usage, "ok"
    return None, "absent"


def _apply_stored_rollout(
    draft: _Draft, invocation: dict[str, object], outcome: dict[str, object]
) -> None:
    error = public_rollout_error(outcome.get("usage_rollout_error"))
    if outcome.get("usage_rollout_error") and error is None:
        draft.missing_evidence.append("codex_rollout_unverified")
    elif error:
        draft.missing_evidence.append(error)
        draft.diagnostic = error
    raw = outcome.get("usage_rollout")
    if not isinstance(raw, dict):
        return
    try:
        rollout = RolloutInterval.model_validate(raw)
    except Exception:
        draft.missing_evidence.append("codex_rollout_unverified")
        return
    if draft.session is None or rollout.session_key != draft.session:
        draft.classification = "conflict"
        draft.diagnostics.append("codex_rollout_session_mismatch")
        draft.exclusion_causes.append("integrity_conflict")
        return
    prior = rollout.prior.model_dump() if rollout.prior else None
    if prior != invocation.get("usage_prefix") or bool(rollout.prior) == draft.bootstrap:
        draft.classification = "conflict"
        draft.diagnostics.append("codex_rollout_unbound")
        draft.exclusion_causes.append("integrity_conflict")
        return
    draft.rollout = rollout
    draft.extra["original_rollout"] = rollout
    draft.prefix_digests.append(rollout.prefix.sha256)
    draft.endpoint = rollout.end
    draft.observed_cumulative = amount_from_native_codex(rollout.end)
    draft.closed = rollout.endpoint_closed
    draft.scope = "session"


def _agree_rollout_stdout(
    draft: _Draft, invocation: dict[str, object], outcome: dict[str, object]
) -> None:
    raw = outcome.get("usage_rollout")
    if not isinstance(raw, dict) or draft.endpoint is None or draft.scope == "turn":
        return
    try:
        rollout = RolloutInterval.model_validate(raw)
        merged = merge_snapshot(rollout.end, draft.endpoint)
    except Exception:
        draft.classification = "conflict"
        draft.diagnostics.append("codex_rollout_conflict")
        draft.exclusion_causes.append("integrity_conflict")
        draft.corrected = empty_amount()
        return
    _apply_stored_rollout(draft, invocation, outcome)
    if draft.rollout is not None:
        draft.endpoint = merged
        draft.observed_cumulative = amount_from_native_codex(merged)
        draft.rollout = draft.rollout.model_copy(update={"end": merged})


def _optional_instant(row: sqlite3.Row, key: str) -> str | None:
    try:
        value = row[key]
    except (IndexError, KeyError):
        return None
    return str(value) if isinstance(value, str) and value else None


def _predecessor_frozen_conflict(item: _Draft, by_attempt: dict[str, _Draft]) -> bool:
    seen: set[str] = set()
    current = item.previous_attempt_id
    while current and current not in seen:
        seen.add(current)
        previous = by_attempt.get(current)
        if previous is None:
            return False
        if (
            previous.extra.get("frozen_rollout_conflict")
            or previous.classification == "conflict"
            or "integrity_conflict" in previous.exclusion_causes
        ):
            return True
        current = previous.previous_attempt_id
    return False


def _attach_stored_rollout_diagnostic(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    row: sqlite3.Row,
) -> None:
    outcome, _invocation = _authenticate(artifacts, row, draft)
    if outcome is None:
        return
    # Turn stdout is an independent increment. A session rollout endpoint
    # cannot contradict that amount or veto a proven turn contribution.
    if draft.scope == "turn" and draft.original.total_tokens is not None:
        return
    error = public_rollout_error(outcome.get("usage_rollout_error"))
    if error is None:
        return
    if error not in draft.diagnostics:
        draft.diagnostics.append(error)
    if error not in draft.missing_evidence:
        draft.missing_evidence.append(error)


def _mark_frozen_evidence_conflict(draft: _Draft, code: str) -> None:
    draft.extra["frozen_rollout_conflict"] = True
    if code not in draft.diagnostics:
        draft.diagnostics.append(code)
    draft.rollout = None
    draft.recovered = False
    stdout_proven = draft.original.total_tokens is not None
    if stdout_proven:
        return
    draft.classification = "conflict"
    if "integrity_conflict" not in draft.exclusion_causes:
        draft.exclusion_causes.append("integrity_conflict")
    draft.corrected = empty_amount()
    draft.correctable = False
    draft.endpoint = None
    draft.closed = False


def _admitted_raw_session(draft: _Draft, conn: sqlite3.Connection) -> str | None:
    if draft.extra.get("session_authenticated") is not True:
        return None
    if not draft.role:
        return None
    raw = draft.extra.get("session_id")
    if not isinstance(raw, str) or not raw.strip():
        return None
    session = _opaque_session_key(draft.session) if draft.session else None
    try:
        if str(UUID(raw)) != raw or (session and session_key(raw) != session):
            return None
    except ValueError:
        return None
    if not _sqlite_identity_ok(conn, draft):
        return None
    return raw


def _has_local_rollout_proof(item: _Draft) -> bool:
    if item.scope == "turn" and item.recovered and item.endpoint is not None:
        return True
    rollout = item.rollout
    if rollout is None:
        return False
    if rollout.first_local is not None or rollout.count > 1:
        try:
            start = rollout.first_local if rollout.first_local is not None else rollout.base
            delta = difference(rollout.end, start)
        except ValueError:
            return False
        return bool(delta.input_tokens or delta.output_tokens or rollout.count > 1)
    return False


def _original_prefixes(draft: _Draft) -> list[RolloutPrefix]:
    prefixes: list[RolloutPrefix] = []
    if draft.launch_prefix is not None:
        prefixes.append(draft.launch_prefix)
    original = draft.extra.get("original_rollout")
    rollout = original if isinstance(original, RolloutInterval) else None
    if rollout is None and draft.bound is not None:
        rollout = draft.bound.rollout
    if rollout is None:
        rollout = draft.rollout
    if rollout is not None:
        prefixes.append(rollout.prefix)
        if rollout.prior is not None:
            prefixes.append(rollout.prior)
    return prefixes


def _revalidate_frozen_codex_evidence(
    drafts: list[_Draft],
    conn: sqlite3.Connection,
    cache: RecoveryCache | None = None,
) -> str | None:
    """Reject rewritten original prefixes before selected reuse or recovered merges."""
    grouped: dict[str, list[_Draft]] = {}
    for draft in drafts:
        if draft.provider != "codex" or not draft.inference:
            continue
        raw = _admitted_raw_session(draft, conn)
        if raw is None:
            continue
        grouped.setdefault(raw, []).append(draft)
    session_conflict = None
    for raw, items in grouped.items():
        prefixes: list[RolloutPrefix] = []
        for draft in items:
            prefixes.extend(_original_prefixes(draft))
        if cache is not None:
            cut = cache.cuts.get(raw)
            if cut is not None and cut.frozen.prefix is not None:
                prefixes.append(cut.frozen.prefix)
        if not prefixes:
            continue
        failed, conflict = inspect_authenticated_prefixes(raw, prefixes)
        if conflict:
            public = public_code(conflict) or "codex_rollout_corrupt"
            session_conflict = session_conflict or public
            for draft in items:
                if _original_prefixes(draft) or (cache is not None and raw in cache.cuts):
                    _mark_frozen_evidence_conflict(draft, public)
            continue
        if not failed:
            continue
        failed_keys = {(prefix.size, prefix.sha256) for prefix in failed}
        public = "codex_rollout_corrupt"
        cut_failed = False
        if cache is not None:
            cut = cache.cuts.get(raw)
            if cut is not None and cut.frozen.prefix is not None:
                cut_failed = (cut.frozen.prefix.size, cut.frozen.prefix.sha256) in failed_keys
        if cut_failed:
            session_conflict = session_conflict or public
        for draft in items:
            owned = {(prefix.size, prefix.sha256) for prefix in _original_prefixes(draft)}
            if owned & failed_keys or cut_failed:
                _mark_frozen_evidence_conflict(draft, public)
    return session_conflict


def _apply_codex_rollout_recovery(drafts: list[_Draft], conn: sqlite3.Connection) -> RecoveryCache:
    attempts: list[RecoveryAttempt] = []
    by_id = {item.attempt_id: item for item in drafts}
    for draft in drafts:
        if draft.provider != "codex" or not draft.inference or draft.classification == "active":
            continue
        session = _opaque_session_key(draft.session) if draft.session else None
        session_id = draft.extra.get("session_id")
        raw = session_id if isinstance(session_id, str) and session_id.strip() else None
        authenticated = draft.extra.get("session_authenticated") is True
        identity_ok = _sqlite_identity_ok(conn, draft)
        if raw is not None:
            try:
                if str(UUID(raw)) != raw or (session and session_key(raw) != session):
                    raw = None
                    authenticated = False
            except ValueError:
                raw = None
                authenticated = False
        if not authenticated or not identity_ok:
            raw = None
        proven = draft.endpoint is not None and draft.diagnostic is None
        attempts.append(
            RecoveryAttempt(
                attempt_id=draft.attempt_id,
                session_id=raw,
                session=session,
                role=draft.role,
                model=draft.configured_model,
                bootstrap=draft.bootstrap,
                previous_attempt_id=draft.previous_attempt_id,
                causal_order=draft.causal_order,
                endpoint=draft.endpoint,
                closed=draft.closed,
                stdout_turn=draft.stdout_turn,
                launch_at=draft.launch_at,
                completed_at=draft.completed_at,
                already_proven=proven,
                failed=draft.status == "failed",
                evidence_ok=authenticated and raw is not None,
                identity_ok=identity_ok,
                diagnostic=draft.diagnostic,
                stdout_ambiguous=draft.stdout_ambiguous,
                launch_prefix=draft.launch_prefix,
                scope=draft.scope,
            )
        )
    chain_scopes: dict[tuple[str, str], set[str]] = {}
    for draft in drafts:
        if draft.provider != "codex" or not draft.inference or not draft.session or not draft.role:
            continue
        if draft.scope in {"turn", "session"} and draft.endpoint is not None:
            # A recovered attempt without stdout must not force session scope
            # onto a chain whose proven stdout contributions are turn-scoped.
            if draft.original.total_tokens is None and draft.scope == "session":
                continue
            chain_scopes.setdefault((draft.session, draft.role), set()).add(draft.scope)
    for attempt in attempts:
        draft = by_id[attempt.attempt_id]
        scopes = chain_scopes.get((draft.session or "", draft.role or ""), set())
        if scopes == {"turn"}:
            attempt.scope = "turn"
            draft.scope = "turn"
            if (
                draft.original.total_tokens is None
                and draft.classification != "conflict"
                and not draft.extra.get("frozen_rollout_conflict")
            ):
                # Live capture may have stored a session cumulative for a
                # missing-stdout attempt. Turn recovery must start from the
                # demonstrated local increment, not that session endpoint.
                draft.endpoint = None
                draft.rollout = None
                draft.closed = False
                if draft.diagnostic in {None, "codex_missing_boundary"}:
                    draft.diagnostic = None
                attempt.endpoint = None
                attempt.closed = False
                attempt.already_proven = False
                if attempt.diagnostic == "codex_scope_changed":
                    attempt.diagnostic = None
                if draft.diagnostic == "codex_scope_changed":
                    draft.diagnostic = None
                draft.diagnostics = [
                    code for code in draft.diagnostics if code != "codex_scope_changed"
                ]
                attempt.diagnostic = draft.diagnostic
                attempt.rollout = None
    cache = recover_codex_attempts(attempts)
    for recovered in attempts:
        draft = by_id[recovered.attempt_id]
        if draft.extra.get("frozen_rollout_conflict"):
            continue
        if recovered.prefix is not None:
            draft.prefix_digests.append(recovered.prefix.sha256)
            draft.extra["rollout_prefix_size"] = recovered.prefix.size
        if recovered.diagnostic:
            code = public_code(recovered.diagnostic) or "codex_rollout_unverified"
            if recovered.diagnostic in {
                "codex_rollout_conflict",
                "codex_rollout_corrupt",
                "codex_rollout_missing",
                "codex_rollout_unsafe",
            } and (
                draft.launch_prefix is not None
                or draft.rollout is not None
                or recovered.diagnostic == "codex_rollout_conflict"
            ):
                _mark_frozen_evidence_conflict(draft, code)
                continue
            if code not in draft.diagnostics:
                draft.diagnostics.append(code)
            if code not in draft.missing_evidence and not recovered.already_proven:
                draft.missing_evidence.append(code)
            if draft.diagnostic is None:
                draft.diagnostic = code
        if recovered.rollback_floor is not None:
            draft.closed = False
            draft.diagnostic = recovered.diagnostic
            continue
        draft.local_increment = recovered.local_increment
        if recovered.already_proven:
            if draft.extra.get("frozen_rollout_conflict"):
                continue
            if recovered.diagnostic == "codex_rollout_conflict":
                draft.classification = "conflict"
                if "codex_rollout_conflict" not in draft.diagnostics:
                    draft.diagnostics.append("codex_rollout_conflict")
                draft.exclusion_causes.append("integrity_conflict")
                draft.corrected = empty_amount()
                draft.correctable = False
                if draft.scope == "turn":
                    draft.endpoint = recovered.endpoint
                    draft.closed = False
                continue
            if recovered.diagnostic in {
                "codex_rollout_unverified",
                "codex_rollout_ambiguous",
            }:
                # A rejected task match cannot enrich independently authenticated
                # stdout with rollout categories or supply a later baseline.
                continue
            if recovered.endpoint is not None and draft.endpoint is not None:
                try:
                    draft.endpoint = merge_snapshot(draft.endpoint, recovered.endpoint)
                    draft.observed_cumulative = amount_from_native_codex(draft.endpoint)
                except ValueError:
                    draft.classification = "conflict"
                    draft.diagnostics.append("codex_rollout_conflict")
                    draft.exclusion_causes.append("integrity_conflict")
                    draft.corrected = empty_amount()
                    continue
            if recovered.rollout is not None and draft.scope != "turn":
                draft.rollout = recovered.rollout
                draft.prefix_digests.append(recovered.rollout.prefix.sha256)
                if recovered.rollout.prior is not None:
                    draft.prefix_digests.append(recovered.rollout.prior.sha256)
            continue
        if (
            recovered.closed
            and not recovered.recovered
            and (recovered.endpoint is not None or recovered.recovered_end is not None)
        ):
            if draft.scope == "turn":
                # Keep the cumulative frontier for later baselines without
                # treating it as a demonstrated turn contribution.
                if recovered.diagnostic:
                    draft.diagnostic = recovered.diagnostic
                continue
            draft.endpoint = recovered.endpoint
            draft.closed = True
            if recovered.diagnostic:
                draft.diagnostic = recovered.diagnostic
            draft.scope = "session"
            if recovered.rollout is not None:
                draft.rollout = recovered.rollout
                draft.prefix_digests.append(recovered.rollout.prefix.sha256)
                if recovered.rollout.prior is not None:
                    draft.prefix_digests.append(recovered.rollout.prior.sha256)
            if draft.source_digest is None and recovered.prefix is not None:
                draft.source_digest = recovered.prefix.sha256
            continue
        if not recovered.recovered or recovered.endpoint is None:
            continue
        if draft.extra.get("frozen_rollout_conflict"):
            continue
        if draft.endpoint is not None and draft.scope != "turn":
            try:
                recovered_end = merge_snapshot(draft.endpoint, recovered.endpoint)
            except ValueError:
                draft.classification = "conflict"
                draft.diagnostics.append("codex_rollout_conflict")
                draft.exclusion_causes.append("integrity_conflict")
                draft.corrected = empty_amount()
                continue
        else:
            recovered_end = recovered.endpoint
        draft.endpoint = recovered_end
        draft.observed_cumulative = amount_from_native_codex(recovered_end)
        draft.closed = recovered.closed
        if draft.scope != "turn":
            draft.scope = "session"
        draft.diagnostic = recovered.diagnostic
        draft.recovered = True
        if recovered.rollout is not None and draft.scope != "turn":
            draft.rollout = recovered.rollout.model_copy(update={"end": recovered_end})
            draft.prefix_digests.append(recovered.rollout.prefix.sha256)
            if recovered.rollout.prior is not None:
                draft.prefix_digests.append(recovered.rollout.prior.sha256)
        if draft.source_digest is None and recovered.prefix is not None:
            draft.source_digest = recovered.prefix.sha256
        draft.correctable = True
        resolved_gaps = {"codex_missing_boundary"}
        if recovered.diagnostic is None:
            resolved_gaps.update({"codex_rollout_attribution_gap", "codex_rollout_global_gap"})
        draft.diagnostics = [code for code in draft.diagnostics if code not in resolved_gaps]
        if draft.scope == "turn" and "codex_scope_changed" in draft.diagnostics:
            draft.diagnostics = [
                code for code in draft.diagnostics if code != "codex_scope_changed"
            ]
        draft.missing_evidence = [
            code
            for code in draft.missing_evidence
            if code
            not in {
                "codex_missing_boundary",
                "codex_rollout_unverified",
                "codex_outcome_unavailable",
            }
        ]
    return cache


def _amount_delta(current: UsageAmount, previous: UsageAmount) -> UsageAmount:
    def _sub(left: int | None, right: int | None) -> int | None:
        if left is None:
            return None
        return max(left - (right or 0), 0)

    return UsageAmount(
        total_tokens=_sub(current.total_tokens, previous.total_tokens),
        input_tokens=_sub(current.input_tokens, previous.input_tokens),
        output_tokens=_sub(current.output_tokens, previous.output_tokens),
        cache_read=_sub(current.cache_read, previous.cache_read),
        cache_write=_sub(current.cache_write, previous.cache_write),
    )


def _finalize_recovered_amounts(drafts: list[_Draft], proven_map: dict[str, UsageAmount]) -> None:
    for item in drafts:
        if item.provider != "codex" or not item.inference:
            continue
        proven = proven_map.get(item.attempt_id, empty_amount())
        item.proven = proven
        proven_total = proven.total_tokens
        corrected_total = item.corrected.total_tokens
        measured_zero = (
            item.recovered and corrected_total == 0 and (proven_total is None or proven_total == 0)
        )
        if measured_zero:
            item.recovered_amount = item.corrected
            if "codex_rollout_recovered" not in item.diagnostics:
                item.diagnostics.append("codex_rollout_recovered")
            continue
        if corrected_total is None or corrected_total <= (proven_total or 0):
            item.recovered_amount = empty_amount()
            continue
        item.recovered_amount = (
            item.corrected if not proven_total else _amount_delta(item.corrected, proven)
        )
        if item.recovered_amount.total_tokens and "codex_rollout_recovered" not in item.diagnostics:
            item.diagnostics.append("codex_rollout_recovered")


def _draft_chain_state(
    item: _Draft,
    carried: dict[str, ChainState] | None = None,
) -> ChainState | None:
    if carried is None or not item.previous_attempt_id:
        return None
    return carried.get(item.previous_attempt_id)


def _draft_chain_floor(
    item: _Draft,
    bounds: dict[str, CodexBoundary],
    carried: dict[str, ChainState] | None = None,
) -> ProviderNativeUsage | None:
    del bounds
    state = _draft_chain_state(item, carried)
    return None if state is None else state.floor


def _draft_chain_complements(
    item: _Draft,
    carried: dict[str, ChainState] | None = None,
) -> dict[str, int] | None:
    state = _draft_chain_state(item, carried)
    return None if state is None else state.complements


def _remember_draft_chain(
    item: _Draft,
    bound: CodexBoundary | None,
    revision: CodexRevision | None,
    carried: dict[str, ChainState],
) -> None:
    previous = carried.get(item.previous_attempt_id) if item.previous_attempt_id else None
    state = copy_chain_state(previous) if previous is not None else ChainState()
    if bound is not None:
        observe_chain_point(
            state,
            scope=bound.scope,
            observations=bound.observations,
            value=bound.value,
            rollout_end=bound.rollout.end if bound.rollout is not None else None,
            contribution=(
                revision.contribution.native
                if revision is not None and revision.contribution is not None
                else None
            ),
            closed=bound.closed,
        )
    carried[item.attempt_id] = state


def _apply_codex_session_deltas(
    drafts: list[_Draft],
    origin_claims: dict[str, list[tuple[int, str, str | None]]],
    *,
    recover_rollouts: bool = False,
) -> None:
    items = [
        item
        for item in drafts
        if item.provider == "codex" and item.inference and item.classification != "active"
    ]
    items.sort(key=lambda item: item.causal_order)
    by_attempt = {item.attempt_id: item for item in items}
    bounds: dict[str, CodexBoundary] = {}
    revisions: dict[str, CodexRevision] = {}
    claimed: dict[str, str] = {}
    carried: dict[str, ChainState] = {}
    for item in items:
        try:
            _apply_one_codex_session_delta(
                item,
                items=items,
                by_attempt=by_attempt,
                bounds=bounds,
                revisions=revisions,
                claimed=claimed,
                origin_claims=origin_claims,
                recover_rollouts=recover_rollouts,
                carried=carried,
            )
        finally:
            _remember_draft_chain(
                item,
                bounds.get(item.attempt_id) or item.bound,
                revisions.get(item.attempt_id) or item.revision,
                carried,
            )


def _apply_one_codex_session_delta(
    item: _Draft,
    *,
    items: list[_Draft],
    by_attempt: dict[str, _Draft],
    bounds: dict[str, CodexBoundary],
    revisions: dict[str, CodexRevision],
    claimed: dict[str, str],
    origin_claims: dict[str, list[tuple[int, str, str | None]]],
    recover_rollouts: bool,
    carried: dict[str, ChainState],
) -> None:
    del items
    if True:
        if item.session:
            earlier = [
                (attempt_id, lineage)
                for rowid, attempt_id, lineage in origin_claims.get(item.session, ())
                if rowid < item.causal_order and attempt_id != item.attempt_id
            ]
            if item.session not in claimed:
                claimed[item.session] = item.attempt_id
            earlier_foreign = [
                attempt_id for attempt_id, lineage in earlier if lineage != item.lineage_root
            ]
            claimed_lineage = next(
                (
                    lineage
                    for _rowid, attempt_id, lineage in origin_claims.get(item.session, ())
                    if attempt_id == claimed[item.session]
                ),
                by_attempt.get(claimed[item.session], item).lineage_root,
            )
            if item.bootstrap and (
                (claimed[item.session] != item.attempt_id and claimed_lineage != item.lineage_root)
                or bool(earlier_foreign)
            ):
                item.reused_origin = True
        if not recover_rollouts:
            if item.from_selection and item.bound is not None and item.revision is not None:
                previous = (
                    bounds.get(item.previous_attempt_id) if item.previous_attempt_id else None
                )
                previous_revision = (
                    revisions.get(item.previous_attempt_id) if item.previous_attempt_id else None
                )
                gap = item.revision.contribution is None and item.revision.diagnostic in {
                    "codex_boundary_gap",
                    "codex_missing_boundary",
                    "codex_unverified_origin",
                    "codex_session_unverified",
                }
                if gap and previous is not None and previous.value is not None:
                    revision = attribute(
                        item.bound,
                        previous,
                        previous_revision,
                        reused_origin=item.reused_origin,
                        floor=_draft_chain_floor(item, bounds, carried)
                        if recover_rollouts
                        else None,
                        complements=_draft_chain_complements(item, carried)
                        if recover_rollouts
                        else None,
                    )
                    bounds[item.attempt_id] = item.bound
                    revisions[item.attempt_id] = revision
                    item.revision = revision
                    item.revision_digest = revision.digest()
                    _apply_revision_amounts(item, revision)
                    return
                bounds[item.attempt_id] = item.bound
                revisions[item.attempt_id] = item.revision
                return
            if item.classification in {"conflict", "unverified_candidate", "not_applicable"}:
                bound = _boundary_from_draft(item, force_gap=True)
                bounds[item.attempt_id] = bound
                revisions[item.attempt_id] = attribute(bound, None, None)
                item.correctable = False
                return
            bound = _boundary_from_draft(item)
            previous = bounds.get(item.previous_attempt_id) if item.previous_attempt_id else None
            previous_revision = (
                revisions.get(item.previous_attempt_id) if item.previous_attempt_id else None
            )
            revision = attribute(
                bound,
                previous,
                previous_revision,
                reused_origin=item.reused_origin,
                floor=_draft_chain_floor(item, bounds, carried),
                complements=_draft_chain_complements(item, carried),
            )
            bounds[item.attempt_id] = bound
            revisions[item.attempt_id] = revision
            item.bound = bound
            item.revision = revision
            item.boundary_digest = bound.digest()
            item.revision_digest = revision.digest()
            _apply_revision_amounts(item, revision)
            if item.settlement in {"pending", "debt"}:
                item.classification = "debt"
            return
        stdout_proven = item.original.total_tokens is not None and item.endpoint is not None
        disputed = (
            item.classification == "conflict"
            or "integrity_conflict" in item.exclusion_causes
            or "codex_rollout_conflict" in item.diagnostics
            or item.stdout_ambiguous
            or "codex_rollout_ambiguous" in item.diagnostics
            or (
                "codex_rollout_attribution_gap" in item.diagnostics
                and not _has_local_rollout_proof(item)
            )
            or item.diagnostic
            in {
                "codex_rollout_ambiguous",
                "codex_rollout_unverified",
                "codex_scope_unverified",
                "codex_counter_discontinuity",
                "codex_invalid_counters",
            }
            or "codex_invalid_counters" in item.diagnostics
            or (
                item.diagnostic == "codex_rollout_attribution_gap"
                and not _has_local_rollout_proof(item)
            )
            or _predecessor_frozen_conflict(item, by_attempt)
            or (item.extra.get("frozen_rollout_conflict") and not stdout_proven)
        )
        preserve_closed_endpoint = (
            disputed
            and item.closed
            and item.endpoint is not None
            and not item.recovered
            and item.diagnostic
            in {
                "codex_rollout_attribution_gap",
                "codex_rollout_global_gap",
                "codex_counter_discontinuity",
            }
            and item.classification != "conflict"
            and "codex_rollout_conflict" not in item.diagnostics
            and not item.stdout_ambiguous
            and "codex_invalid_counters" not in item.diagnostics
        )
        preserve_proven_stdout = (
            stdout_proven
            and (item.scope == "turn" or item.bootstrap)
            and item.classification != "conflict"
            and "codex_rollout_conflict" not in item.diagnostics
            and not item.stdout_ambiguous
            and "codex_invalid_counters" not in item.diagnostics
            and item.diagnostic
            not in {
                "codex_counter_discontinuity",
                "codex_invalid_counters",
                "codex_scope_unverified",
            }
            and (
                item.diagnostic in {"codex_rollout_ambiguous", "codex_rollout_unverified"}
                or "codex_rollout_ambiguous" in item.diagnostics
                or "codex_rollout_unverified" in item.diagnostics
            )
        )
        if disputed:
            bound = _boundary_from_draft(
                item, force_gap=not (preserve_closed_endpoint or preserve_proven_stdout)
            )
            local_proof = _has_local_rollout_proof(item)
            proven_bound = (
                bound.model_copy(update={"diagnostic": None})
                if bound.value is not None
                and (
                    preserve_proven_stdout
                    or (
                        preserve_closed_endpoint
                        and item.diagnostic != "codex_counter_discontinuity"
                        and stdout_proven
                        and local_proof
                    )
                )
                else bound
            )
            previous = bounds.get(item.previous_attempt_id) if item.previous_attempt_id else None
            previous_revision = (
                revisions.get(item.previous_attempt_id) if item.previous_attempt_id else None
            )
            bounds[item.attempt_id] = bound
            revisions[item.attempt_id] = attribute(
                proven_bound,
                previous if preserve_proven_stdout else None,
                previous_revision if preserve_proven_stdout else None,
                reused_origin=item.reused_origin,
                floor=_draft_chain_floor(item, bounds, carried),
                complements=_draft_chain_complements(item, carried),
            )
            item.bound = bound
            item.revision = revisions[item.attempt_id]
            item.boundary_digest = bound.digest()
            item.revision_digest = item.revision.digest()
            _apply_revision_amounts(item, item.revision)
            if (
                item.classification == "conflict"
                or "codex_rollout_conflict" in item.diagnostics
                or item.extra.get("frozen_rollout_conflict")
                or _predecessor_frozen_conflict(item, by_attempt)
            ):
                item.classification = "conflict"
                item.corrected = empty_amount()
            item.correctable = False
            return
        if item.from_selection and item.bound is not None and item.revision is not None:
            previous = bounds.get(item.previous_attempt_id) if item.previous_attempt_id else None
            previous_revision = (
                revisions.get(item.previous_attempt_id) if item.previous_attempt_id else None
            )
            rebuilt = (
                item.local_increment is not None
                or item.recovered
                or (
                    item.rollout is not None
                    and (
                        item.bound.rollout is None
                        or item.bound.value != item.endpoint
                        or item.revision.contribution is None
                    )
                )
                or (
                    item.diagnostic
                    in {
                        "codex_rollout_ambiguous",
                        "codex_rollout_attribution_gap",
                        "codex_rollout_global_gap",
                    }
                    or item.stdout_ambiguous
                )
                or (
                    item.bound is not None
                    and item.endpoint is not None
                    and item.bound.value != item.endpoint
                )
                or (
                    item.bound is not None
                    and item.rollout is not None
                    and item.bound.rollout != item.rollout
                )
                or (item.bound is not None and item.bound.scope != item.scope)
                or item.revision.diagnostic == "codex_scope_changed"
                or "codex_scope_changed" in item.diagnostics
            )
            if rebuilt:
                bound = _boundary_from_draft(item)
                stdout_proven = item.original.total_tokens is not None and item.endpoint is not None
                local_proof = _has_local_rollout_proof(item)
                proven_bound = (
                    bound.model_copy(update={"diagnostic": None})
                    if stdout_proven
                    and local_proof
                    and item.closed
                    and not item.recovered
                    and item.diagnostic
                    in {"codex_rollout_attribution_gap", "codex_rollout_global_gap"}
                    and bound.value is not None
                    else bound
                )
                revision = attribute(
                    proven_bound,
                    previous,
                    previous_revision,
                    reused_origin=item.reused_origin,
                    local_increment=item.local_increment,
                    floor=_draft_chain_floor(item, bounds, carried),
                    complements=_draft_chain_complements(item, carried),
                )
                bounds[item.attempt_id] = bound
                revisions[item.attempt_id] = revision
                item.bound = bound
                item.revision = revision
                item.boundary_digest = bound.digest()
                item.revision_digest = revision.digest()
                _apply_revision_amounts(item, revision)
                return
            gap = item.revision.contribution is None and item.revision.diagnostic in {
                "codex_boundary_gap",
                "codex_missing_boundary",
                "codex_unverified_origin",
                "codex_session_unverified",
            }
            if (
                gap
                and previous is not None
                and previous.value is not None
                and item.diagnostic
                not in {
                    "codex_rollout_ambiguous",
                    "codex_rollout_attribution_gap",
                    "codex_rollout_conflict",
                }
                and not item.stdout_ambiguous
            ):
                bound = _boundary_from_draft(item)
                revision = attribute(
                    bound,
                    previous,
                    previous_revision,
                    reused_origin=item.reused_origin,
                    floor=_draft_chain_floor(item, bounds, carried),
                    complements=_draft_chain_complements(item, carried),
                )
                bounds[item.attempt_id] = bound
                revisions[item.attempt_id] = revision
                item.bound = bound
                item.revision = revision
                item.boundary_digest = bound.digest()
                item.revision_digest = revision.digest()
                _apply_revision_amounts(item, revision)
                return
            bounds[item.attempt_id] = item.bound
            revisions[item.attempt_id] = item.revision
            return
        if item.classification in {"conflict", "unverified_candidate", "not_applicable"}:
            bound = _boundary_from_draft(item, force_gap=True)
            bounds[item.attempt_id] = bound
            revisions[item.attempt_id] = attribute(bound, None, None)
            item.correctable = False
            return
        bound = _boundary_from_draft(item)
        previous = bounds.get(item.previous_attempt_id) if item.previous_attempt_id else None
        previous_revision = (
            revisions.get(item.previous_attempt_id) if item.previous_attempt_id else None
        )
        revision = attribute(
            bound,
            previous,
            previous_revision,
            reused_origin=item.reused_origin,
            local_increment=item.local_increment,
            floor=_draft_chain_floor(item, bounds, carried),
            complements=_draft_chain_complements(item, carried),
        )
        bounds[item.attempt_id] = bound
        revisions[item.attempt_id] = revision
        item.bound = bound
        item.revision = revision
        item.boundary_digest = bound.digest()
        item.revision_digest = revision.digest()
        _apply_revision_amounts(item, revision)
        if item.settlement in {"pending", "debt"}:
            item.classification = "debt"


def _apply_revision_amounts(item: _Draft, revision: CodexRevision) -> None:
    stale = {
        "codex_boundary_gap",
        "codex_missing_boundary",
        "codex_unverified_origin",
        "codex_session_unverified",
        "codex_historical_cumulative_overlap",
    }
    item.exclusion_causes = [cause for cause in item.exclusion_causes if cause not in stale]
    item.diagnostics = [code for code in item.diagnostics if code not in stale]
    item.excluded = empty_amount()
    if revision.contribution is not None:
        item.corrected = amount_from_normalized(revision.contribution.normalized)
        item.classification = "known" if revision.coverage == "complete" else "partial"
        item.correctable = True
    else:
        item.corrected = empty_amount()
        item.correctable = False
        if item.classification not in {"conflict", "unverified_candidate"}:
            item.classification = "unknown"
        if item.original.total_tokens is not None:
            item.excluded = item.original
    if revision.diagnostic:
        code = public_code(revision.diagnostic) or "codex_boundary_gap"
        item.exclusion_causes.append(code)
        item.diagnostics.append(code)
    if (
        item.original.total_tokens is not None
        and item.corrected.total_tokens is not None
        and item.original.total_tokens > item.corrected.total_tokens
    ):
        item.excluded = UsageAmount(
            total_tokens=item.original.total_tokens - item.corrected.total_tokens,
            input_tokens=None,
            output_tokens=None,
            cache_read=None,
            cache_write=None,
        )
        item.exclusion_causes.append("codex_historical_cumulative_overlap")


def _boundary_from_draft(item: _Draft, *, force_gap: bool = False) -> CodexBoundary:
    digest = authorized_digest(item.fact_digest) or canonical_sha256(
        {"attempt_id": item.attempt_id}
    )
    source = item.source_digest or next(
        (value for value in item.source_digests if authorized_digest(value)), None
    )
    observations = tuple(
        obs.observation_id for obs in item.observations if authorized_digest(obs.observation_id)
    ) or (
        (canonical_sha256({"attempt_id": item.attempt_id, "endpoint": True}),)
        if item.endpoint is not None
        else ()
    )
    value = None if force_gap else item.endpoint
    diagnostic = item.diagnostic
    session = item.session if authorized_digest(item.session) else None
    envelope = item.envelope
    fence = item.fence
    if value is not None and (
        session is None
        or source is None
        or item.scope == "unverified"
        or (item.rollout is None and (not envelope or not fence or not observations))
    ):
        value = None
        diagnostic = diagnostic or "codex_missing_boundary"
    if value is None and diagnostic is None:
        diagnostic = "codex_missing_boundary"
    if diagnostic and not diagnostic.startswith("codex_"):
        diagnostic = "codex_missing_boundary"
    rollout = item.rollout if value is not None else None
    try:
        return CodexBoundary(
            attempt_id=item.attempt_id,
            run_id=item.run_id,
            dispatch_id=item.dispatch_id or item.attempt_id,
            fence=fence,
            envelope=envelope,
            role=item.role or "implementer",
            stage=item.stage or "initial",
            session_key=session,
            bootstrap=item.bootstrap,
            previous_attempt_id=item.previous_attempt_id,
            source_digest=authorized_digest(source),
            fact_digest=digest,
            observations=observations,
            evidence_digests=tuple(
                sorted({value for value in item.source_digests if authorized_digest(value)})
            ),
            ordinal=(item.ordinal or 1) if value is not None else 0,
            scope=item.scope if session else "unverified",
            rollout=rollout,
            fallback_base=item.fallback_base if value is not None and rollout is None else None,
            fallback_task=item.fallback_task if value is not None and rollout is None else None,
            launch_digest=item.launch_digest if rollout or item.fallback_task else None,
            value=value,
            first_snapshot=item.first_snapshot if value is not None else None,
            closed=bool(item.closed and value is not None),
            diagnostic=diagnostic,
        )
    except Exception:
        return CodexBoundary(
            attempt_id=item.attempt_id,
            run_id=item.run_id,
            dispatch_id=item.dispatch_id or item.attempt_id,
            fence=None,
            envelope=None,
            role=item.role or "implementer",
            stage=item.stage or "initial",
            session_key=session,
            bootstrap=item.bootstrap,
            previous_attempt_id=item.previous_attempt_id,
            source_digest=None,
            fact_digest=canonical_sha256({"attempt_id": item.attempt_id}),
            observations=(),
            evidence_digests=(),
            ordinal=0,
            scope="unverified",
            value=None,
            closed=False,
            diagnostic="codex_missing_boundary",
        )


def _verify_committed_sources(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    observations: tuple[UsageObservationV1, ...],
) -> str:
    for item in observations:
        path = relative_source_path(item.source_artifact_path)
        digest = authorized_digest(item.source_artifact_sha256)
        if path is None or digest is None:
            draft.diagnostics.append("usage_source_uncontained")
            return "conflict"
        _data, state = _read_source(artifacts, draft, path, digest)
        if state == "conflict":
            return "conflict"
        if state == "technical":
            draft.technical_error = True
            return "technical"
    return "ok"


def _read_preview_artifact(
    artifacts: ReadOnlyProtectedArtifactStore,
    draft: _Draft,
    path: str,
    expected: str | None,
    *,
    limit: int,
) -> tuple[bytes | None, str]:
    """Bind each relative source to its expected digest and actual read outcome."""
    data = None
    observed = ""
    try:
        if relative_source_path(path) is None:
            raise ValueError("invalid run-relative path")
        root = artifacts.run_root(draft.run_id)
        # Check lexical components before resolution can turn a dangling link into absence.
        candidate = root
        for part in path.split("/"):
            candidate /= part
            info = candidate.lstat()
            if stat.S_ISLNK(info.st_mode):
                raise ValueError("artifact path must not traverse a symlink")
        if not stat.S_ISREG(info.st_mode) or (os.name != "nt" and info.st_mode & 0o077):
            raise ProtectedArtifactError("artifact has unsafe type or permissions")
        if info.st_size > limit:
            raise ProtectedArtifactError("artifact exceeds size limit")
        if expected is not None:
            data = artifacts.read_verified_bytes(
                draft.run_id, path, expected_sha256=expected, max_bytes=limit
            )
            observed = expected
        else:
            # Candidate observations and unbound journals have no single preselected hash.
            candidate = resolve_run_relative_path(root, path)
            with candidate.open("rb") as stream:
                payload = stream.read(limit + 1)
            if len(payload) > limit:
                raise ProtectedArtifactError("artifact exceeds size limit")
            observed = hashlib.sha256(payload).hexdigest()
            data = payload
        state = "ok"
    except ArtifactHashMismatch as exc:
        observed = exc.actual_sha256
        state = "conflict"
        draft.diagnostics.append("usage_source_digest_mismatch")
    except FileNotFoundError:
        state = "absent"
    except OSError:
        state = "technical"
    except ValueError as exc:
        state = "absent" if _error_kind(str(exc)) == "absent" else "conflict"
        if state == "conflict":
            draft.diagnostics.append(
                "usage_source_symlink" if "symlink" in str(exc) else "usage_source_uncontained"
            )
    except ProtectedArtifactError as exc:
        kind = _error_kind(str(exc))
        state = "conflict" if kind == "integrity" else kind
        if state == "conflict":
            draft.diagnostics.append("usage_source_digest_mismatch")
    draft.artifact_evidence.add((path, expected or "", state, observed))
    if observed and observed not in draft.source_digests:
        draft.source_digests.append(observed)
    return data, state


def _read_source(
    artifacts: ReadOnlyProtectedArtifactStore,
    draft: _Draft,
    path: str,
    digest: str | None,
    *,
    journal: bool = False,
    limit: int = _SOURCE_LIMIT,
) -> tuple[bytes | None, str]:
    data, state = _read_preview_artifact(artifacts, draft, path, digest, limit=limit)
    if state == "absent" and not journal:
        draft.diagnostics.append("usage_source_absent_kept_verified")
    elif state == "technical":
        draft.technical_error = True
        draft.diagnostics.append("usage_source_read_error")
    elif state == "conflict":
        draft.classification = "conflict"
        draft.exclusion_causes.append("integrity_conflict")
    return data, state


def _authenticate(
    artifacts: ReadOnlyProtectedArtifactStore,
    row: sqlite3.Row,
    draft: _Draft,
) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    try:
        run_root = artifacts.run_root(draft.run_id)
        missing = False
        for key in (
            "result_artifact_path",
            "stdout_artifact_path",
            "stderr_artifact_path",
        ):
            relative = row[key]
            if relative and not (run_root / str(relative)).is_file():
                missing = True
        invocation = run_root / "attempts" / str(row["attempt_id"]) / "invocation-evidence.json"
        if not invocation.is_file():
            missing = True
        if missing:
            if draft.original.total_tokens is None:
                draft.missing_evidence.append("attempt_evidence_unavailable")
            else:
                draft.diagnostics.append("attempt_evidence_unavailable_kept_verified")
            return None, None
        authenticated = authenticate_process_attempt(
            run_root, row, effect_kind=str(row["effect_kind"])
        )
    except (ProcessOutputIntegrityError, ValueError) as exc:
        kind = _error_kind(str(exc))
        if kind == "integrity":
            draft.classification = "conflict"
            draft.diagnostics.append("attempt_evidence_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            return None, None
        if kind == "technical":
            draft.technical_error = True
            draft.diagnostics.append("attempt_evidence_read_error")
            return None, None
        if draft.original.total_tokens is None:
            draft.missing_evidence.append("attempt_evidence_unavailable")
        else:
            draft.diagnostics.append("attempt_evidence_unavailable_kept_verified")
        return None, None
    except OSError:
        draft.technical_error = True
        draft.diagnostics.append("attempt_evidence_read_error")
        return None, None
    if draft.provider == "cursor" and authenticated.outcome is not None:
        _register_sdk_dependencies(draft, authenticated.invocation, authenticated.outcome)
    return authenticated.outcome, authenticated.invocation


def _error_kind(message: str) -> str:
    lowered = message.lower()
    if any(marker in lowered for marker in _ABSENT_MARKERS):
        return "absent"
    if "exceeds" in lowered or "size" in lowered:
        return "technical"
    if any(marker in lowered for marker in _INTEGRITY_MARKERS):
        return "integrity"
    return "technical"


def _stdout_complete(outcome: Mapping[str, object]) -> bool:
    if "stdout_truncated" in outcome:
        return outcome.get("stdout_truncated") is False
    return not (outcome.get("review_output_truncated") or outcome.get("output_incomplete"))


def _amount_from_observations(
    observations: tuple[UsageObservationV1, ...],
    *,
    provider: str | None = None,
    scope: str | None = None,
) -> UsageAmount:
    if not observations:
        return empty_amount()
    items = observations
    if provider == "codex" and scope == "session":
        items = (max(observations, key=lambda item: item.source_event_ordinal),)
    total = 0
    input_tokens = 0
    output_tokens = 0
    cache_read = 0
    cache_write = 0
    saw_input = saw_output = saw_read = saw_write = True
    for item in items:
        if not isinstance(item.normalized, NormalizedUsage):
            return empty_amount()
        total += item.normalized.total_tokens
        if item.normalized.input_total is None:
            saw_input = False
        else:
            input_tokens += item.normalized.input_total
        if item.normalized.output_total is None:
            saw_output = False
        else:
            output_tokens += item.normalized.output_total
        if item.normalized.cache_read is None:
            saw_read = False
        else:
            cache_read += item.normalized.cache_read
        if item.normalized.cache_write is None:
            saw_write = False
        else:
            cache_write += item.normalized.cache_write
    return UsageAmount(
        total_tokens=total,
        input_tokens=input_tokens if saw_input else None,
        output_tokens=output_tokens if saw_output else None,
        cache_read=cache_read if saw_read else None,
        cache_write=cache_write if saw_write else None,
    )


def _role(
    effect: str, row: sqlite3.Row
) -> tuple[
    Literal["cursor", "codex"],
    Literal["implementer", "reviewer"],
    Literal["initial", "correction", "review"],
]:
    if effect in CODEX_ATTEMPT_EFFECT_KINDS:
        return "codex", "reviewer", "review"
    if effect in IMPLEMENTER_ATTEMPT_EFFECT_KINDS:
        stage: Literal["initial", "correction", "review"] = "initial"
        try:
            payload = json.loads(str(row["effect_payload"]))
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and payload.get("turn") == "correction":
            stage = "correction"
        return "codex", "implementer", stage
    stage = "initial"
    try:
        payload = json.loads(str(row["effect_payload"]))
    except json.JSONDecodeError:
        payload = None
    if isinstance(payload, dict):
        iteration = payload.get("iteration")
        if isinstance(iteration, int) and not isinstance(iteration, bool) and iteration > 1:
            stage = "correction"
    return "cursor", "implementer", stage


def _load_runs(conn: sqlite3.Connection) -> dict[str, dict[str, object]]:
    runs: dict[str, dict[str, object]] = {}
    for row in conn.execute(
        "SELECT run_id, state_payload, state_payload_sha256, version FROM scheduler_runs ORDER BY run_id"
    ):
        project = None
        sequence_id = None
        corrupt = False
        sessions: dict[str, str] = {}
        session_ids: dict[str, str] = {}
        payload = str(row["state_payload"])
        stored = str(row["state_payload_sha256"])
        run_id = str(row["run_id"])
        if payload_sha256(payload) != stored:
            corrupt = True
        else:
            try:
                state = json.loads(payload)
            except json.JSONDecodeError:
                corrupt = True
                state = None
            if isinstance(state, dict):
                stored_id = state.get("run_id")
                checkpoint = state.get("codex")
                if stored_id != run_id or (
                    "codex" in state and checkpoint is not None and not isinstance(checkpoint, dict)
                ):
                    corrupt = True
                if not corrupt:
                    context = state.get("context")
                    if isinstance(context, dict):
                        raw_project = context.get("project_name")
                        if isinstance(raw_project, str):
                            project = raw_project
                        sequence = context.get("sequence")
                        if isinstance(sequence, dict) and isinstance(
                            sequence.get("sequence_id"), str
                        ):
                            sequence_id = sequence["sequence_id"]
                        checkpoint = checkpoint if isinstance(checkpoint, dict) else {}
                        for role, ctx_key in (
                            ("reviewer", "codex"),
                            ("implementer", "codex_implementer"),
                        ):
                            binding = context.get(ctx_key)
                            sid = None
                            if isinstance(checkpoint, dict):
                                sid = checkpoint.get(f"{role}_session_id")
                            if not sid and isinstance(binding, dict):
                                sid = binding.get("session_id")
                            if isinstance(sid, str) and sid.strip():
                                sessions[role] = session_key(sid)
                                session_ids[role] = sid
            else:
                corrupt = True
        runs[run_id] = {
            "project_name": None if corrupt else project,
            "sequence_id": None if corrupt else sequence_id,
            "digest": stored,
            "version": int(row["version"]),
            "corrupt": corrupt,
            "codex_sessions": {} if corrupt else sessions,
            "codex_session_ids": {} if corrupt else session_ids,
        }
    return runs


def _load_sequences(conn: sqlite3.Connection) -> tuple[str, ...]:
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "scheduler_sequences" not in tables:
        return ()
    return tuple(
        str(row[0])
        for row in conn.execute("SELECT sequence_id FROM scheduler_sequences ORDER BY sequence_id")
    )


def _lineage_roots(conn: sqlite3.Connection, run_ids: tuple[str, ...]) -> dict[str, str]:
    parent: dict[str, str] = {run_id: run_id for run_id in run_ids}
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    for table, source, successor, status in _LINEAGE_TABLES:
        if table not in tables:
            continue
        query = f"SELECT {source}, {successor} FROM {table}"
        params: tuple[object, ...] = ()
        if status is not None:
            query += " WHERE status = ?"
            params = (status,)
        for row in conn.execute(query, params):
            parent[str(row[1])] = str(row[0])
    roots: dict[str, str] = {}
    for run_id in run_ids:
        seen: set[str] = set()
        current = run_id
        while current in parent and parent[current] != current and current not in seen:
            seen.add(current)
            current = parent[current]
        roots[run_id] = current
    return roots


def _summarize(
    runs: Mapping[str, object],
    sequences: tuple[str, ...],
    lineages: Mapping[str, str],
    drafts: list[_Draft],
    publishers: int,
    idle_runs: int,
) -> RecalculateSummary:
    counts = {
        "active": 0,
        "non_inference": 0,
        "not_applicable": 0,
        "unknown": 0,
        "partial": 0,
        "known": 0,
        "debt": 0,
        "conflict": 0,
        "unverified_candidate": 0,
    }
    original = corrected = excluded = None
    pending = 0
    by_role: dict[str, int] = {}
    by_model: dict[str, int] = {}
    by_lineage: dict[str, int] = {}
    projects = {meta.get("project_name") for meta in runs.values() if isinstance(meta, dict)}
    projects.discard(None)
    for item in drafts:
        counts[item.classification] = counts.get(item.classification, 0) + 1
        if item.classification in {"debt", "active"} or item.settlement in {"pending", "debt"}:
            pending += 1
        if item.classification in {"known", "partial", "debt"}:
            original = add_known(original, item.original.total_tokens)
            corrected = add_known(corrected, item.corrected.total_tokens)
            if item.corrected.total_tokens is not None:
                if item.role:
                    by_role[item.role] = by_role.get(item.role, 0) + item.corrected.total_tokens
                if item.configured_model:
                    by_model[item.configured_model] = (
                        by_model.get(item.configured_model, 0) + item.corrected.total_tokens
                    )
                if item.lineage_root:
                    by_lineage[item.lineage_root] = (
                        by_lineage.get(item.lineage_root, 0) + item.corrected.total_tokens
                    )
        excluded = add_known(excluded, item.excluded.total_tokens)
        if item.classification in {"unknown", "unverified_candidate", "conflict"}:
            original = add_known(original, item.original.total_tokens)
    return RecalculateSummary(
        projects=len(projects),
        runs=len(runs),
        sequences=len(sequences),
        lineages=len(set(lineages.values()) or runs),
        attempts=len(drafts),
        publishers=publishers,
        idle_runs=idle_runs,
        original_known_total=original,
        corrected_known_total=corrected,
        excluded_total=excluded,
        pending=pending,
        corrected_by_role=tuple(sorted(by_role.items())),
        corrected_by_model=tuple(sorted(by_model.items())),
        corrected_by_lineage=tuple(sorted(by_lineage.items())),
        **counts,
    )


def _input_payload(
    schema: int,
    runs: Mapping[str, Mapping[str, object]],
    drafts: list[_Draft],
    sequences: tuple[str, ...],
    lineages: Mapping[str, str],
    idle: tuple[str, ...],
    publishers: tuple[str, ...],
    *,
    truncated: bool,
    technical: bool,
) -> dict[str, object]:
    return {
        "schema": schema,
        "truncated": truncated,
        "technical": technical,
        "runs": [
            {
                "run_id": run_id,
                "digest": meta["digest"],
                "version": meta["version"],
                "project": meta.get("project_name"),
                "sequence": meta.get("sequence_id"),
                "corrupt": bool(meta.get("corrupt")),
            }
            for run_id, meta in sorted(runs.items())
        ],
        "sequences": list(sequences),
        "idle_runs": list(idle),
        "publishers": list(publishers),
        "lineages": [{"run_id": run_id, "root": root} for run_id, root in sorted(lineages.items())],
        "attempts": [
            {
                "attempt_id": item.attempt_id,
                "run_id": item.run_id,
                "effect": item.effect_kind,
                "status": item.status,
                "dispatch": item.dispatch_id,
                "role": item.role,
                "stage": item.stage,
                "model": item.configured_model,
                "project": item.project_name,
                "sequence": item.sequence_id,
                "sources": sorted(set(item.source_digests)),
                "artifact_evidence": sorted(item.artifact_evidence),
                "observation_sources": item.extra.get("observation_sources"),
                "prefixes": sorted(set(item.prefix_digests)),
                "original": item.original.model_dump(mode="json"),
                "observed": item.observed_cumulative.model_dump(mode="json"),
                "endpoint": None
                if item.endpoint is None
                else item.endpoint.model_dump(mode="json"),
                "fact": item.fact_digest,
                "events": item.extra.get("cursor_event_digest"),
                "binding": item.binding_digest,
                "revision": item.revision_digest,
                "boundary": item.boundary_digest,
                "publisher": item.publisher_attempt_id,
                "previous": item.previous_attempt_id,
                "settlement": item.settlement,
                "launch": item.launch_digest,
                "fence": item.fence,
                "envelope": item.envelope,
                "technical": item.technical_error,
            }
            for item in sorted(drafts, key=lambda value: (value.run_id, value.attempt_id))
        ],
    }


def _proposal_payload(
    drafts: list[_Draft],
    summary: RecalculateSummary,
    *,
    input_digest: str,
    fitness: str,
    inventory_complete: bool,
    fit_to_publish: bool,
    diagnostics: tuple[str, ...],
) -> dict[str, object]:
    return {
        "input_digest": input_digest,
        "summary": summary.model_dump(mode="json"),
        "fitness": fitness,
        "inventory_complete": inventory_complete,
        "fit_to_publish": fit_to_publish,
        "diagnostics": sorted({code for item in diagnostics if (code := public_code(item))}),
        "attempts": [
            {
                "attempt_id": item.attempt_id,
                "run_id": item.run_id,
                "classification": item.classification,
                "original": item.original.model_dump(mode="json"),
                "observed": item.observed_cumulative.model_dump(mode="json"),
                "corrected": item.corrected.model_dump(mode="json"),
                "excluded": item.excluded.model_dump(mode="json"),
                "causes": sorted(set(item.exclusion_causes)),
                "missing": sorted(set(item.missing_evidence)),
                "diagnostics": sorted(set(item.diagnostics)),
                "events": item.extra.get("cursor_event_digest"),
                "project": item.project_name,
                "sequence": item.sequence_id,
                "publisher": item.publisher_attempt_id,
                "technical": item.technical_error,
            }
            for item in sorted(drafts, key=lambda value: (value.run_id, value.attempt_id))
        ],
    }


def _freeze(item: _Draft) -> RecalculateAttempt:
    counters = _publication_counters(item)

    def codes(values: list[str]) -> tuple[str, ...]:
        cleaned = []
        for value in values:
            safe = public_code(value) or (
                "redacted" if redact_preview_text(value) == "redacted" else None
            )
            if safe:
                cleaned.append(safe)
        return tuple(sorted(set(cleaned)))

    return RecalculateAttempt(
        run_id=item.run_id,
        attempt_id=item.attempt_id,
        project_name=item.project_name,
        sequence_id=item.sequence_id,
        lineage_root=item.lineage_root,
        provider=item.provider,
        role=item.role,
        stage=item.stage,
        configured_model=item.configured_model,
        classification=item.classification,  # type: ignore[arg-type]
        original=item.original,
        observed_cumulative=item.observed_cumulative,
        corrected=item.corrected,
        excluded=item.excluded,
        proven=item.proven,
        recovered=item.recovered_amount,
        exclusion_causes=codes(item.exclusion_causes),
        missing_evidence=codes(item.missing_evidence),
        diagnostics=codes(item.diagnostics),
        source_digests=tuple(sorted(set(item.source_digests))),
        prefix_digests=tuple(sorted(set(item.prefix_digests))),
        publisher_attempt_id=item.publisher_attempt_id,
        effect_kind=item.effect_kind,
        correctable=item.correctable,
        corrected_native=counters[0],
        corrected_normalized=counters[1],
        session_key=_opaque_session_key(item.session),
        previous_attempt_id=item.previous_attempt_id,
        inference=item.inference,
    )


def _apply_identity_session_evidence(conn: sqlite3.Connection, drafts: list[_Draft]) -> None:
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "scheduler_codex_usage_identities" not in tables:
        return
    for draft in drafts:
        identity = conn.execute(
            """
            SELECT session_key FROM scheduler_codex_usage_identities
            WHERE attempt_id = ?
            """,
            (draft.attempt_id,),
        ).fetchone()
        if identity is None:
            continue
        expected = _opaque_session_key(draft.session)
        if expected is None or expected == str(identity[0]):
            continue
        draft.classification = "conflict"
        draft.diagnostics.append("codex_session_mismatch")
        draft.exclusion_causes.append("integrity_conflict")


def _opaque_session_key(value: str | None) -> str | None:
    if value is None:
        return None
    if _OPAQUE_SESSION_KEY.fullmatch(value):
        return value
    return session_key(value)


def _category_evidence(drafts: list[_Draft]) -> list[dict[str, object]]:
    evidence: list[dict[str, object]] = []
    for item in sorted(drafts, key=lambda value: (value.run_id, value.attempt_id)):
        native, normalized = _publication_counters(item)
        evidence.append(
            {
                "attempt_id": item.attempt_id,
                "run_id": item.run_id,
                "native": None if native is None else native.model_dump(mode="json"),
                "normalized": None if normalized is None else normalized.model_dump(mode="json"),
                "observations": [
                    {
                        "observation_id": observation.observation_id,
                        "payload_sha256": canonical_sha256(
                            {
                                "availability": observation.availability,
                                "capture_complete": observation.capture_complete,
                                "native": observation.native.model_dump(mode="json"),
                                "normalization_version": observation.normalization_version,
                                "observation_id": observation.observation_id,
                                "schema_version": observation.schema_version,
                                "normalized": observation.normalized.model_dump(mode="json"),
                            }
                        ),
                        "availability": observation.availability,
                        "capture_complete": observation.capture_complete,
                        "native": observation.native.model_dump(mode="json"),
                        "normalized": observation.normalized.model_dump(mode="json"),
                    }
                    for observation in sorted(
                        item.observations, key=lambda value: value.observation_id
                    )
                ],
            }
        )
    return evidence


def _publication_counters(
    item: _Draft,
) -> tuple[ProviderNativeUsage | None, NormalizedUsage | None]:
    if item.corrected.total_tokens is None:
        return None, None
    if item.revision is not None and item.revision.contribution is not None:
        contribution = item.revision.contribution
        if contribution.normalized.total_tokens == item.corrected.total_tokens:
            return contribution.native, contribution.normalized
    matching = [
        observation
        for observation in item.observations
        if observation.normalized.total_tokens == item.corrected.total_tokens
    ]
    if len(matching) == 1:
        return matching[0].native, matching[0].normalized
    if item.provider == "cursor" and item.observation_native is not None:
        try:
            native, normalized = normalize_cursor_usage(
                item.observation_native.model_dump(mode="json"), recorded=True
            )
        except ValueError:
            return None, None
        if normalized.total_tokens == item.corrected.total_tokens:
            return native, normalized
    return None, None


def _valid_bound(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= _MAX_BOUND


def _valid_digest(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _valid_job_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(char in "0123456789abcdef" for char in value)
    )


def _show(value: int | None) -> str:
    return "unknown" if value is None else str(value)


def _amount_text(amount: UsageAmount | None) -> str:
    if amount is None:
        return "total=-/in=-/out=-/cr=-/cw=-"
    return (
        f"total={_show(amount.total_tokens)}"
        f"/in={_show(amount.input_tokens)}"
        f"/out={_show(amount.output_tokens)}"
        f"/cr={_show(amount.cache_read)}"
        f"/cw={_show(amount.cache_write)}"
    )


def _pairs(values: tuple[tuple[str, int], ...]) -> str:
    if not values:
        return "-"
    return ",".join(f"{key}:{amount}" for key, amount in values)


def _stopped_worker_transition(
    payload: UsageFactPayloadV1, fact: sqlite3.Row, row: sqlite3.Row
) -> bool:
    if payload.terminal_status != "uncertain" or str(row["status"]) != "cancelled":
        return False
    if str(fact["binding_kind"]) != "ledger_attempt":
        return False
    fence = fact["completion_fence_id"]
    if fence not in (None, ""):
        return False
    _kind, expected = _ledger_binding(str(row["attempt_id"]), "uncertain", None)
    return str(fact["binding_sha256"]) == expected


def _cursor_fact_publisher_owned(
    conn: sqlite3.Connection,
    fact: sqlite3.Row,
    observation_ids: tuple[str, ...],
    publisher_id: str,
    logical_attempt_id: str,
    settlement: str | None = None,
) -> bool:
    expected_origin = "ingestion" if publisher_id == logical_attempt_id else "reconciliation"
    if str(fact["import_origin"]) != expected_origin:
        return False
    try:
        provenance = json.loads(str(fact["provenance_json"]))
    except json.JSONDecodeError:
        return False
    if isinstance(provenance, dict):
        recorded = provenance.get("publisher_attempt_id")
        if isinstance(recorded, str) and recorded != publisher_id:
            return False
        origin = provenance.get("import_origin")
        if isinstance(origin, str) and origin != expected_origin:
            return False
    if not observation_ids:
        return True
    selected_publishers: set[str] = set()
    selected_origins: set[str] = set()
    for observation_id in observation_ids:
        row = conn.execute(
            """
            SELECT publisher_attempt_id, import_origin, provenance_json
            FROM scheduler_usage_observations
            WHERE observation_id = ?
            """,
            (observation_id,),
        ).fetchone()
        if row is None:
            return False
        selected_publishers.add(str(row["publisher_attempt_id"]))
        selected_origins.add(str(row["import_origin"]))
        try:
            observed = json.loads(str(row["provenance_json"]))
        except json.JSONDecodeError:
            return False
        if isinstance(observed, dict):
            recorded = observed.get("publisher_attempt_id")
            if isinstance(recorded, str) and recorded != str(row["publisher_attempt_id"]):
                return False
            observed_origin = observed.get("import_origin")
            if isinstance(observed_origin, str) and observed_origin != str(row["import_origin"]):
                return False
    if settlement in {"pending", "debt"}:
        return True
    if publisher_id not in selected_publishers:
        return False
    return not selected_origins or expected_origin in selected_origins


def _authenticated_fact_publishers(conn: sqlite3.Connection, attempt_id: str) -> set[str]:
    allowed = {attempt_id}
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "scheduler_cursor_sdk_reconciliations" not in tables:
        return allowed
    rows = conn.execute(
        """
        SELECT attempt.attempt_id
        FROM scheduler_cursor_sdk_reconciliations AS reconciliation
        JOIN scheduler_effects AS effect
          ON effect.run_id = reconciliation.run_id
         AND effect.effect_kind = ?
         AND json_extract(effect.effect_payload, '$.recovery_key') = reconciliation.recovery_key
        JOIN scheduler_attempts AS attempt ON attempt.dispatch_id = effect.dispatch_id
        WHERE reconciliation.source_attempt_id = ?
        """,
        (RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND, attempt_id),
    ).fetchall()
    allowed.update(str(row[0]) for row in rows)
    return allowed


def _preview_journal(
    artifacts: ReadOnlyProtectedArtifactStore,
    draft: _Draft,
    relative: str,
    digest: str | None,
) -> str:
    path = relative_source_path(relative)
    if path is None:
        draft.classification = "conflict"
        draft.diagnostics.append("usage_source_uncontained")
        draft.exclusion_causes.append("integrity_conflict")
        return "conflict"
    _, state = _read_source(artifacts, draft, path, digest, journal=True)
    if state == "ok" and digest is None:
        if draft.original.total_tokens is None:
            draft.missing_evidence.append("cursor_identity_unverified")
            draft.classification = "unknown"
        return "unverified"
    return state


def _apply_journal_state(draft: _Draft, state: str) -> bool:
    if state == "ok":
        return True
    if state == "technical":
        draft.technical_error = True
        if "usage_source_read_error" not in draft.diagnostics:
            draft.diagnostics.append("usage_source_read_error")
        return False
    if state == "conflict":
        draft.classification = "conflict"
        if "cursor_identity_mismatch" not in draft.diagnostics:
            draft.diagnostics.append("cursor_identity_mismatch")
        if "integrity_conflict" not in draft.exclusion_causes:
            draft.exclusion_causes.append("integrity_conflict")
        return False
    if state == "unverified":
        if draft.original.total_tokens is not None:
            return True
        if "cursor_identity_unverified" not in draft.missing_evidence:
            draft.missing_evidence.append("cursor_identity_unverified")
        draft.classification = "unknown"
        return False
    if draft.original.total_tokens is not None:
        if "usage_source_absent_kept_verified" not in draft.diagnostics:
            draft.diagnostics.append("usage_source_absent_kept_verified")
        return True
    if "cursor_identity_unverified" not in draft.missing_evidence:
        draft.missing_evidence.append("cursor_identity_unverified")
    draft.classification = "unknown"
    return False


def _cursor_publication_covered(
    publisher: ProviderNativeUsage, previous: ProviderNativeUsage
) -> bool:
    if publisher.total_tokens is None or previous.total_tokens is None:
        return False
    if publisher.total_tokens > previous.total_tokens:
        return False
    return publisher == previous or cursor_extends(publisher, previous, promote=True)


def _cursor_revision_compatible(
    source: _Draft, native: ProviderNativeUsage, amount: UsageAmount
) -> bool:
    if source.corrected.total_tokens is None or amount.total_tokens is None:
        return True
    if amount.total_tokens == source.corrected.total_tokens:
        return True
    previous = source.observation_native
    if previous is None:
        return False
    return cursor_extends(native, previous, promote=True) or cursor_extends(
        previous, native, promote=True
    )


def _select_cursor_publication(
    previous: ProviderNativeUsage | None,
    independent: tuple[object, ProviderNativeUsage, NormalizedUsage] | None,
    totals: list[tuple[ProviderNativeUsage, NormalizedUsage]],
    *,
    invalid: bool,
    conflict: bool,
) -> tuple[ProviderNativeUsage, NormalizedUsage, bool] | None:
    terminal = totals[0] if len(totals) == 1 else None
    if independent is not None and terminal is not None and not conflict:
        if cursor_extends(independent[1], terminal[0], promote=True) and cursor_reasoning_fits(
            independent[0] if isinstance(independent[0], dict) else {}, terminal[0]
        ):
            return terminal[0], terminal[1], False
        return independent[1], independent[2], True
    if independent is not None and (terminal is None or conflict or invalid):
        if (
            previous is not None
            and independent[1].total_tokens is not None
            and previous.total_tokens is not None
            and independent[1].total_tokens > previous.total_tokens
            and (terminal is None or invalid)
        ):
            return independent[1], independent[2], True
        if previous is None or (
            independent[1].total_tokens is not None
            and previous.total_tokens is not None
            and independent[1].total_tokens >= previous.total_tokens
        ):
            return independent[1], independent[2], True
    if terminal is not None and previous is None:
        return terminal[0], terminal[1], False
    if (
        terminal is not None
        and previous is not None
        and cursor_extends(previous, terminal[0], promote=True)
        and not conflict
    ):
        return terminal[0], terminal[1], False
    return None


def _direct_cursor_unsent(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    invocation: dict[str, object],
    outcome: dict[str, object],
) -> bool:
    if outcome.get("failure_kind") != "cursor_sdk_creation_readiness_hold":
        return False
    journal = outcome.get("journal_path")
    digest = authorized_digest(outcome.get("journal_sha256"))
    if isinstance(journal, str) and journal:
        state = _preview_journal(artifacts, draft, journal, digest)
        if state == "technical":
            return True
        if state == "conflict":
            return True
        if state != "ok":
            return False
    if not direct_unsent(artifacts, invocation, outcome):
        return False
    draft.classification = "not_applicable"
    draft.corrected = empty_amount()
    return True


def _inspect_observation_bytes(
    artifacts: ReadOnlyProtectedArtifactStore, draft: _Draft, path: str
) -> tuple[bytes | None, str]:
    return _read_preview_artifact(artifacts, draft, path, None, limit=MAX_USAGE_OBSERVATION_BYTES)


def _earlier_identity_snapshot(
    payload: bytes,
    *,
    source: str,
    native: str,
    run_id: str,
    expected_digest: str | None,
    actual_digest: str,
) -> bool:
    if not expected_digest or actual_digest != expected_digest:
        return False
    try:
        item = UsageObservationV1.model_validate_json(payload)
    except Exception:
        return False
    return (
        item.provider == "cursor"
        and item.scheduler_attempt_id == source
        and item.native_key == native
        and item.run_id == run_id
    )


def _logical_observation_digest(
    conn: sqlite3.Connection,
    artifacts: ReadOnlyProtectedArtifactStore,
    source: _Draft,
) -> str | None:
    row = conn.execute(
        """
        SELECT attempt.*, effect.effect_kind
        FROM scheduler_attempts AS attempt
        JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
        WHERE attempt.attempt_id = ?
        """,
        (source.attempt_id,),
    ).fetchone()
    if row is None:
        return None
    outcome, _invocation = _authenticate(artifacts, row, source)
    if outcome is None:
        return None
    bindings = outcome.get("usage_observations")
    if isinstance(bindings, list) and bindings and isinstance(bindings[0], dict):
        return authorized_digest(bindings[0].get("sha256"))
    return None


def _authenticate_selected_observation_sources(
    conn: sqlite3.Connection,
    draft: _Draft,
    fact: sqlite3.Row,
    observation_ids: tuple[str, ...],
) -> None:
    bindings: list[dict[str, str]] = []
    try:
        fact_paths = json.loads(str(fact["source_paths"]))
        fact_digests = json.loads(str(fact["source_digests"]))
    except json.JSONDecodeError as exc:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
        ) from exc
    if not isinstance(fact_paths, list) or not isinstance(fact_digests, list):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
        )
    for observation_id in observation_ids:
        row = conn.execute(
            """
            SELECT source_dispatch_id, source_relative_path, source_digest, provenance_json
            FROM scheduler_usage_observations
            WHERE observation_id = ?
            """,
            (observation_id,),
        ).fetchone()
        if row is None:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            )
        dispatch = str(row["source_dispatch_id"])
        path = str(row["source_relative_path"])
        digest = str(row["source_digest"])
        if dispatch != draft.dispatch_id:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            )
        try:
            provenance = json.loads(str(row["provenance_json"]))
        except json.JSONDecodeError as exc:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            ) from exc
        if isinstance(provenance, dict):
            recorded_path = provenance.get("source_relative_path")
            recorded_digest = provenance.get("source_digest")
            if isinstance(recorded_path, str) and recorded_path != path:
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                )
            if isinstance(recorded_digest, str) and recorded_digest != digest:
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                )
        if fact_paths and fact_digests:
            if len(fact_paths) != len(fact_digests) or (path, digest) not in set(
                zip(fact_paths, fact_digests, strict=True)
            ):
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                )
        elif (fact_paths and path not in fact_paths) or (
            fact_digests and digest not in fact_digests
        ):
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            )
        bindings.append({"dispatch": dispatch, "path": path, "digest": digest})
    try:
        fact_provenance = json.loads(str(fact["provenance_json"]))
    except json.JSONDecodeError as exc:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
        ) from exc
    if isinstance(fact_provenance, dict):
        recorded_paths = fact_provenance.get("source_paths")
        recorded_digests = fact_provenance.get("source_digests")
        if isinstance(recorded_paths, list) and recorded_paths != fact_paths:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            )
        if isinstance(recorded_digests, list) and recorded_digests != fact_digests:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            )
    draft.extra["observation_sources"] = bindings


def _pinned_publication_state(
    conn: sqlite3.Connection,
    artifacts: ReadOnlyProtectedArtifactStore,
    draft: _Draft,
    invocation: dict[str, object],
    outcome: dict[str, object],
    *,
    source: str,
    publisher: str,
) -> str:
    _register_sdk_dependencies(draft, invocation, outcome)
    digest = None
    native = outcome.get("native_run_id")
    diagnostic_digest = None
    bindings = outcome.get("usage_observations")
    if isinstance(bindings, list) and bindings and isinstance(bindings[0], dict):
        digest = authorized_digest(bindings[0].get("sha256"))
    record_digest = authorized_digest(outcome.get("reconciliation_record_sha256"))
    record_path = relative_source_path(outcome.get("reconciliation_record_path"))
    if record_digest and record_path:
        payload, state = _read_source(
            artifacts, draft, record_path, record_digest, limit=_RECONCILIATION_RECORD_LIMIT
        )
        if payload is None:
            return state
        try:
            record = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            draft.classification = "conflict"
            draft.diagnostics.append("usage_source_digest_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            return "conflict"
        if isinstance(record, dict):
            if digest is None:
                digest = authorized_digest(record.get("usage_observation_sha256"))
            native = record.get("native_run_id") or native
            diagnostic_digest = authorized_digest(
                record.get("usage_conflict_metadata_sha256")
                or record.get("usage_invalid_metadata_sha256")
            )
    if diagnostic_digest:
        try:
            iteration = int(str(invocation["iteration"]))
        except (KeyError, TypeError, ValueError):
            draft.classification = "conflict"
            draft.diagnostics.append("cursor_identity_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            return "conflict"
        metadata_path = cursor_sdk_attempt_metadata_rel(iteration, publisher)
        meta_payload, meta_state = _read_source(artifacts, draft, metadata_path, diagnostic_digest)
        if meta_payload is None:
            return meta_state
        if not digest:
            return "ok"
    if not digest or not isinstance(native, str) or not native:
        return "absent"
    identity = usage_observation_id(
        provider="cursor",
        role="implementer",
        scheduler_attempt_id=source,
        native_key=native,
    )
    present_ok = False
    technical = False
    revision_mismatch = False
    identity_mismatch = False
    earlier_snapshot = False
    revision_path = f"usage/revisions/{digest[:2]}/{digest}.json"
    identity_path = usage_observation_rel(identity)
    revision_bytes, revision_state = _inspect_observation_bytes(artifacts, draft, revision_path)
    identity_bytes, identity_state = _inspect_observation_bytes(artifacts, draft, identity_path)
    if revision_state == "technical" or identity_state == "technical":
        technical = True
    if revision_state == "conflict":
        revision_mismatch = True
    elif revision_bytes is not None:
        if hashlib.sha256(revision_bytes).hexdigest() == digest:
            present_ok = True
        else:
            revision_mismatch = True
    if identity_state == "conflict":
        identity_mismatch = True
    elif identity_bytes is not None:
        identity_digest = hashlib.sha256(identity_bytes).hexdigest()
        if identity_digest == digest:
            present_ok = True
        else:
            earlier_digest = _logical_observation_digest(conn, artifacts, draft)
            if earlier_digest is None and present_ok:
                pass
            elif _earlier_identity_snapshot(
                identity_bytes,
                source=source,
                native=native,
                run_id=draft.run_id,
                expected_digest=earlier_digest,
                actual_digest=identity_digest,
            ):
                earlier_snapshot = True
            else:
                identity_mismatch = True
    if technical:
        draft.technical_error = True
        draft.diagnostics.append("usage_source_read_error")
        return "technical"
    if revision_mismatch or identity_mismatch:
        draft.classification = "conflict"
        if "usage_source_digest_mismatch" not in draft.diagnostics:
            draft.diagnostics.append("usage_source_digest_mismatch")
        draft.exclusion_causes.append("integrity_conflict")
        return "conflict"
    if present_ok:
        return "ok"
    if earlier_snapshot:
        return "absent"
    return "absent"


def _merge_source_checkpoint(
    source: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    invocation: dict[str, object],
    outcome: dict[str, object],
    publisher: str,
) -> None:
    if source.envelope:
        return
    evidence = CursorEvidence()
    try:
        recovered = interrupted_sdk_usage(
            artifacts,
            invocation,
            outcome,
            publisher=publisher,
            source=source.attempt_id,
            dispatch=source.dispatch_id or source.attempt_id,
            run_id=source.run_id,
            event_parts=evidence,
        )
    except Exception:
        source.diagnostics.append("cursor_usage_checkpoint_invalid")
        source.extra["cursor_usage_disqualified"] = True
        return
    if evidence.invalid and "invalid_cursor_usage_evidence" not in source.diagnostics:
        source.diagnostics.append("invalid_cursor_usage_evidence")
    if evidence.conflict:
        source.classification = "conflict"
        source.diagnostics.append("conflicting_cursor_usage_evidence")
        source.exclusion_causes.append("integrity_conflict")
        source.extra["cursor_usage_disqualified"] = True
        if recovered is None:
            return
    if recovered is None:
        return
    source.diagnostics.append("cursor_usage_journal_recovered")
    if evidence.events:
        source.extra["cursor_events"] = evidence.events
    if source.fact_digest is None and source.corrected.total_tokens is None:
        _retain_cursor_amount(
            source,
            recovered.native,
            recovered.normalized,
            publisher,
            partial=True,
        )


def _retain_independent_cursor_conflict(
    source: _Draft,
    independent: tuple[object, ProviderNativeUsage, NormalizedUsage] | None,
    totals: list[tuple[ProviderNativeUsage, NormalizedUsage]],
    publisher_attempt_id: str,
    *,
    already_conflict: bool,
    new_offsets: bool,
) -> None:
    if independent is None or source.fact_digest is not None:
        return
    amount = amount_from_normalized(independent[2])
    if source.corrected.total_tokens is None:
        _retain_cursor_amount(
            source,
            independent[1],
            independent[2],
            publisher_attempt_id,
            partial=True,
        )
        return
    if already_conflict and not new_offsets:
        return
    if (
        len(totals) == 1
        and independent[1].total_tokens is not None
        and independent[1].total_tokens == totals[0][0].total_tokens
        and amount.total_tokens is not None
        and amount.total_tokens >= source.corrected.total_tokens
    ):
        _retain_cursor_amount(
            source,
            independent[1],
            independent[2],
            publisher_attempt_id,
            partial=True,
        )


def _retain_cursor_amount(
    source: _Draft,
    native: ProviderNativeUsage,
    normalized: NormalizedUsage,
    publisher_attempt_id: str,
    *,
    partial: bool,
) -> None:
    amount = amount_from_normalized(normalized)
    if source.fact_digest is not None:
        if source.original.total_tokens is None:
            return
        if source.corrected.total_tokens is None:
            source.corrected = amount
        return
    source.original = amount
    source.corrected = amount
    source.observed_cumulative = amount
    source.observation_native = native
    source.publisher_attempt_id = publisher_attempt_id
    if source.classification != "conflict":
        source.classification = "partial" if partial else "known"


def _cursor_native_agrees(left: ProviderNativeUsage, right: ProviderNativeUsage) -> bool:
    try:
        return cursor_extends(left, right, promote=True) and cursor_extends(
            right, left, promote=True
        )
    except Exception:
        return False


def _status_compatible(
    payload: UsageFactPayloadV1, fact: sqlite3.Row, row: sqlite3.Row, attempt_status: str
) -> bool:
    if payload.terminal_status == attempt_status:
        return True
    return _stopped_worker_transition(payload, fact, row)


def _fact_binding_ok(payload: UsageFactPayloadV1, fact: sqlite3.Row, row: sqlite3.Row) -> bool:
    kind = str(fact["binding_kind"])
    digest = str(fact["binding_sha256"])
    fence = fact["completion_fence_id"]
    fence_text = str(fence) if fence else None
    if _stopped_worker_transition(payload, fact, row):
        _expected_kind, expected = _ledger_binding(str(row["attempt_id"]), "uncertain", None)
        return kind == "ledger_attempt" and digest == expected and fence_text is None
    expected_kind, expected = _binding(row)
    if kind != expected_kind or digest != expected:
        return False
    return fence_text == _fence(row)


def _origin_claims(
    conn: sqlite3.Connection,
    runs: Mapping[str, Mapping[str, object]],
    lineages: Mapping[str, str],
    sessions: set[str],
) -> dict[str, list[tuple[int, str, str | None]]]:
    claims: dict[str, list[tuple[int, str, str | None]]] = {}
    if not sessions:
        return claims
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    placeholders = ",".join("?" for _ in sessions)
    session_params = tuple(sorted(sessions))
    if "scheduler_codex_usage_identities" in tables:
        for row in conn.execute(
            f"""
            SELECT identity.session_key, identity.attempt_id, attempt.rowid AS attempt_rowid,
                   attempt.run_id
            FROM scheduler_codex_usage_identities AS identity
            JOIN scheduler_attempts AS attempt ON attempt.attempt_id = identity.attempt_id
            WHERE identity.session_key IN ({placeholders})
            """,
            session_params,
        ):
            run_id = str(row["run_id"])
            claims.setdefault(str(row["session_key"]), []).append(
                (
                    int(row["attempt_rowid"]),
                    str(row["attempt_id"]),
                    lineages.get(run_id, run_id),
                )
            )
    relevant_runs = tuple(
        run_id
        for run_id, meta in runs.items()
        if isinstance((codex_sessions := meta.get("codex_sessions")), dict)
        and sessions.intersection(
            str(value) for value in codex_sessions.values() if isinstance(value, str)
        )
    )
    if not relevant_runs:
        for session, items in claims.items():
            claims[session] = sorted(set(items))
        return claims
    bootstrap = {
        BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND: "implementer",
        BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND: "reviewer",
    }
    latest: dict[tuple[str, str], tuple[int, str]] = {}
    run_placeholders = ",".join("?" for _ in relevant_runs)
    for row in conn.execute(
        f"""
        SELECT attempt.attempt_id, attempt.run_id, attempt.rowid AS attempt_rowid,
               effect.effect_kind
        FROM scheduler_attempts AS attempt
        JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
        WHERE effect.effect_kind IN (?, ?)
          AND attempt.run_id IN ({run_placeholders})
        """,
        (
            BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND,
            BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND,
            *relevant_runs,
        ),
    ):
        role = bootstrap.get(str(row["effect_kind"]))
        if role is None:
            continue
        key = (str(row["run_id"]), role)
        rowid = int(row["attempt_rowid"])
        current = latest.get(key)
        if current is None or rowid >= current[0]:
            latest[key] = (rowid, str(row["attempt_id"]))
    for (run_id, role), (rowid, attempt_id) in latest.items():
        run_sessions = runs.get(run_id, {}).get("codex_sessions")
        if not isinstance(run_sessions, dict):
            continue
        claimed = run_sessions.get(role)
        if not isinstance(claimed, str) or claimed not in sessions:
            continue
        claims.setdefault(claimed, []).append((rowid, attempt_id, lineages.get(run_id, run_id)))
    for session, items in claims.items():
        claims[session] = sorted(set(items))
    return claims


def _attempt_counts(conn: sqlite3.Connection, run_ids: tuple[str, ...]) -> dict[str, int]:
    counts = {run_id: 0 for run_id in run_ids}
    if not run_ids:
        return counts
    for row in conn.execute("SELECT run_id, COUNT(*) FROM scheduler_attempts GROUP BY run_id"):
        run_id = str(row[0])
        if run_id in counts:
            counts[run_id] = int(row[1])
    return counts


def _verify_available_journal(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    outcome: dict[str, object],
) -> bool:
    journal_rel = relative_source_path(outcome.get("journal_path"))
    journal_digest = authorized_digest(outcome.get("journal_sha256"))
    if journal_rel is None:
        return True
    journal_state = _preview_journal(artifacts, draft, journal_rel, journal_digest)
    if journal_state == "ok":
        return True
    return _apply_journal_state(draft, journal_state)


def _pinned_observation_bindings(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    outcome: dict[str, object],
) -> list[tuple[str, str]] | None:
    found: list[tuple[str, str]] = []
    bindings = outcome.get("usage_observations")
    if isinstance(bindings, list):
        for item in bindings:
            if not isinstance(item, dict):
                continue
            digest = authorized_digest(item.get("sha256"))
            path = relative_source_path(item.get("path"))
            if digest and path:
                found.append((path, digest))
    if found:
        return found
    record_digest = authorized_digest(outcome.get("reconciliation_record_sha256"))
    record_path = relative_source_path(outcome.get("reconciliation_record_path"))
    if record_digest is None or record_path is None:
        return found
    payload, state = _read_source(
        artifacts, draft, record_path, record_digest, limit=_RECONCILIATION_RECORD_LIMIT
    )
    if payload is None:
        if state == "technical":
            draft.technical_error = True
            draft.diagnostics.append("usage_source_read_error")
            return None
        if state == "conflict":
            return None
        return found
    try:
        record = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        draft.classification = "conflict"
        draft.diagnostics.append("usage_source_digest_mismatch")
        draft.exclusion_causes.append("integrity_conflict")
        return None
    if not isinstance(record, dict):
        return found
    digest = authorized_digest(record.get("usage_observation_sha256"))
    native = record.get("native_run_id") or outcome.get("native_run_id")
    if digest is None or not isinstance(native, str) or not native:
        return found
    identity = usage_observation_id(
        provider="cursor",
        role="implementer",
        scheduler_attempt_id=draft.attempt_id,
        native_key=native,
    )
    return [
        (usage_observation_rel(identity), digest),
        (f"usage/revisions/{digest[:2]}/{digest}.json", digest),
    ]


def _verify_pinned_observation_metadata(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    outcome: dict[str, object],
) -> bool:
    bindings = _pinned_observation_bindings(draft, artifacts, outcome)
    if bindings is None:
        return False
    for path, digest in bindings:
        data, state = _inspect_observation_bytes(artifacts, draft, path)
        if state == "absent":
            continue
        if state == "technical":
            draft.technical_error = True
            draft.diagnostics.append("usage_source_read_error")
            return False
        if state == "conflict" or data is None:
            draft.classification = "conflict"
            draft.diagnostics.append("usage_source_digest_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            return False
        if hashlib.sha256(data).hexdigest() != digest:
            continue
        try:
            observation = UsageObservationV1.model_validate_json(data)
        except Exception:
            draft.classification = "conflict"
            draft.diagnostics.append("cursor_identity_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            return False
        source_path = relative_source_path(observation.source_artifact_path)
        source_digest = authorized_digest(observation.source_artifact_sha256)
        if source_path is None or source_digest is None:
            continue
        _payload, source_state = _read_source(artifacts, draft, source_path, source_digest)
        if source_state == "absent":
            continue
        if source_state == "technical":
            draft.technical_error = True
            if "usage_source_read_error" not in draft.diagnostics:
                draft.diagnostics.append("usage_source_read_error")
            return False
        return source_state != "conflict"
    return True


def _verify_bound_observation_files(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    outcome: dict[str, object],
) -> bool:
    bindings = outcome.get("usage_observations")
    if not isinstance(bindings, list):
        return True
    for item in bindings:
        if not isinstance(item, dict):
            continue
        digest = authorized_digest(item.get("sha256"))
        path = relative_source_path(item.get("path"))
        if digest is None or path is None:
            continue
        data, state = _inspect_observation_bytes(artifacts, draft, path)
        if state == "absent":
            if draft.original.total_tokens is not None:
                draft.diagnostics.append("usage_source_absent_kept_verified")
                continue
            continue
        if state == "technical":
            draft.technical_error = True
            draft.diagnostics.append("usage_source_read_error")
            return False
        if state == "conflict" or data is None:
            draft.classification = "conflict"
            draft.diagnostics.append("usage_source_digest_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            return False
        if hashlib.sha256(data).hexdigest() != digest:
            draft.classification = "conflict"
            draft.diagnostics.append("usage_source_digest_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            return False
    return True


def _authenticate_committed_observation_files(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    outcome: dict[str, object],
) -> bool:
    authorized: dict[str, str] = {}
    bindings = outcome.get("usage_observations")
    if isinstance(bindings, list):
        for item in bindings:
            if not isinstance(item, dict):
                continue
            path = relative_source_path(item.get("path"))
            digest = authorized_digest(item.get("sha256"))
            if path and digest:
                authorized[path] = digest
    earlier = next(iter(authorized.values()), None)
    for observation in draft.observations:
        identity = usage_observation_rel(observation.observation_id)
        authorized.setdefault(identity, earlier or "")
    for path, digest in authorized.items():
        data, state = _inspect_observation_bytes(artifacts, draft, path)
        if state == "absent":
            continue
        if state == "technical":
            draft.technical_error = True
            draft.diagnostics.append("usage_source_read_error")
            return False
        if state == "conflict" or data is None:
            draft.classification = "conflict"
            draft.diagnostics.append("usage_source_digest_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            return False
        actual = hashlib.sha256(data).hexdigest()
        if not digest:
            continue
        if actual == digest:
            continue
        native = outcome.get("native_run_id")
        if (
            digest
            and earlier
            and actual == earlier
            and isinstance(native, str)
            and _earlier_identity_snapshot(
                data,
                source=draft.attempt_id,
                native=native,
                run_id=draft.run_id,
                expected_digest=earlier,
                actual_digest=actual,
            )
        ):
            continue
        if not digest and earlier and actual == earlier:
            continue
        draft.classification = "conflict"
        draft.diagnostics.append("usage_source_digest_mismatch")
        draft.exclusion_causes.append("integrity_conflict")
        return False
    return True


def _observation_artifact_digest(
    outcome: dict[str, object],
    observation: UsageObservationV1,
    artifacts: ReadOnlyProtectedArtifactStore,
    draft: _Draft,
) -> str | None:
    expected = usage_observation_rel(observation.observation_id)
    bindings = outcome.get("usage_observations")
    if isinstance(bindings, list):
        for item in bindings:
            if not isinstance(item, dict):
                continue
            digest = authorized_digest(item.get("sha256"))
            path = relative_source_path(item.get("path"))
            if digest and path == expected:
                return digest
    journal_digest = outcome.get("journal_sha256")
    journal = outcome.get("journal_path")
    if isinstance(journal_digest, str) and isinstance(journal, str):
        journal_state = _preview_journal(artifacts, draft, journal, journal_digest)
        if journal_state != "ok":
            if journal_state == "conflict":
                draft.classification = "conflict"
                draft.diagnostics.append("cursor_identity_mismatch")
                draft.exclusion_causes.append("integrity_conflict")
            elif journal_state == "technical":
                draft.technical_error = True
                draft.diagnostics.append("usage_source_read_error")
            return None
        try:
            records = authenticate_sdk_recovery_journal(
                resolve_run_relative_path(artifacts.run_root(draft.run_id), journal),
                expected_sha256=journal_digest,
                expected_binding={
                    "attempt_id": draft.attempt_id,
                    "dispatch_id": draft.dispatch_id or draft.attempt_id,
                },
            )
            pinned = records[-1].get("usage_observation_sha256")
            return authorized_digest(pinned)
        except Exception:
            draft.classification = "conflict"
            draft.diagnostics.append("cursor_identity_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            return None
    del draft
    return None


def _recover_interrupted_cursor(
    draft: _Draft,
    artifacts: ReadOnlyProtectedArtifactStore,
    invocation: dict[str, object],
    outcome: dict[str, object],
    *,
    publisher: str | None = None,
) -> UsageObservationV1 | None:
    evidence = CursorEvidence()
    journal = cursor_sdk_attempt_journal_rel(draft.attempt_id)
    journal_digest = authorized_digest(
        invocation.get("source_journal_sha256") or outcome.get("journal_sha256")
    )
    journal_state = _preview_journal(artifacts, draft, journal, journal_digest)
    if journal_state != "ok":
        _apply_journal_state(draft, journal_state)
        return None
    try:
        recovered = interrupted_sdk_usage(
            artifacts,
            invocation,
            outcome,
            publisher=publisher or draft.attempt_id,
            source=draft.attempt_id,
            dispatch=draft.dispatch_id or draft.attempt_id,
            run_id=draft.run_id,
            event_parts=evidence,
        )
    except Exception as exc:
        kind = _error_kind(str(exc))
        if kind == "technical":
            draft.technical_error = True
            draft.diagnostics.append("usage_source_read_error")
            return None
        if kind == "integrity":
            draft.classification = "conflict"
            draft.diagnostics.append("usage_source_digest_mismatch")
            draft.exclusion_causes.append("integrity_conflict")
            return None
        draft.diagnostics.append("cursor_usage_checkpoint_invalid")
        return None
    if evidence.invalid:
        draft.diagnostics.append("invalid_cursor_usage_evidence")
    if evidence.conflict:
        draft.classification = "conflict"
        draft.diagnostics.append("conflicting_cursor_usage_evidence")
        draft.exclusion_causes.append("integrity_conflict")
        if recovered is None:
            return None
    if recovered is not None:
        draft.diagnostics.append("cursor_usage_journal_recovered")
        if evidence.events:
            draft.extra["cursor_events"] = evidence.events
    return recovered


def _proven_no_session_quota(
    draft: _Draft,
    invocation: dict[str, object],
    outcome: dict[str, object],
    observations: tuple[UsageObservationV1, ...],
) -> bool:
    return (
        draft.bootstrap
        and draft.role == "implementer"
        and invocation.get("effect_kind") == BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND
        and not outcome.get("session_id")
        and not invocation.get("session_id")
        and not observations
        and outcome.get("run_id") == draft.run_id
        and outcome.get("usage_limit") is True
        and outcome.get("bootstrap_uncertainty_reason") == "missing_identity"
        and outcome.get("output_incomplete") is False
        and outcome.get("worktree_unchanged") is True
        and outcome.get("work_observed") is False
        and bool(outcome.get("wait_intent_sha256"))
        and bool(draft.fence)
        and bool(draft.envelope)
    )


def _load_cursor_event_parts(
    conn: sqlite3.Connection, observation_ids: tuple[str, ...]
) -> tuple[dict[str, ProviderNativeUsage], str | None]:
    parts: dict[str, ProviderNativeUsage] = {}
    fingerprints: list[dict[str, object]] = []
    for observation_id in observation_ids:
        row = conn.execute(
            """
            SELECT provenance_json, source_event_offsets, native_payload
            FROM scheduler_usage_observations
            WHERE observation_id = ?
            """,
            (observation_id,),
        ).fetchone()
        if row is None:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            )
        try:
            provenance = json.loads(str(row["provenance_json"]))
        except json.JSONDecodeError as exc:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            ) from exc
        try:
            offsets = json.loads(str(row["source_event_offsets"]))
        except json.JSONDecodeError as exc:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            ) from exc
        if not isinstance(offsets, list) or any(not isinstance(item, str) for item in offsets):
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            )
        if not isinstance(provenance, dict) or "cursor_events" not in provenance:
            continue
        events = provenance.get("cursor_events")
        if events is None or events == {}:
            if offsets:
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                )
            continue
        if not isinstance(events, dict):
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
            )
        prior_parts: dict[str, ProviderNativeUsage] = {}
        for key, value in events.items():
            if not isinstance(key, str):
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                )
            try:
                prior_parts[key] = ProviderNativeUsage.model_validate(value)
            except Exception as exc:
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                ) from exc
        if prior_parts:
            try:
                previous = ProviderNativeUsage.model_validate_json(str(row["native_payload"]))
                aggregate = cursor_event_union({}, prior_parts)[1]
            except Exception as exc:
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                ) from exc
            prior_cumulative = (
                bool(isinstance(provenance, dict) and provenance.get("cursor_cumulative", False))
                or not prior_parts
            )
            if (
                set(prior_parts) not in (set(offsets), {canonical_sha256(item) for item in offsets})
                or (not prior_cumulative and aggregate != previous)
                or (
                    prior_cumulative
                    and (
                        not cursor_extends(aggregate, previous, promote=True)
                        or not cursor_reasoning_fits(prior_parts, previous)
                    )
                )
            ):
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CORRUPTION, "usage statistics payload is invalid"
                )
            parts.update(prior_parts)
            fingerprints.append(
                {
                    "offsets": sorted(prior_parts),
                    "events": {
                        key: value.model_dump(mode="json")
                        for key, value in sorted(prior_parts.items())
                    },
                    "cumulative": prior_cumulative,
                }
            )
    digest = canonical_sha256(fingerprints) if fingerprints else None
    return parts, digest


def _reconstruct_cursor_event_parts(
    draft: _Draft, artifacts: ReadOnlyProtectedArtifactStore
) -> dict[str, ProviderNativeUsage]:
    parts: dict[str, ProviderNativeUsage] = {}
    for observation in draft.observations:
        try:
            raw = artifacts.read_verified_bytes(
                draft.run_id,
                observation.source_artifact_path,
                expected_sha256=observation.source_artifact_sha256,
                max_bytes=1024 * 1024,
            )
            metadata = json.loads(raw.decode("utf-8"))
        except Exception:
            continue
        if not isinstance(metadata, dict) or "stream_usage" not in metadata:
            continue
        try:
            batch = _metadata_events(metadata)
        except Exception:
            continue
        parts.update(batch.parts)
    return parts


def _sdk_from_authenticated_metadata(
    draft: _Draft, metadata: dict[str, object]
) -> tuple[ProviderNativeUsage, NormalizedUsage] | None:
    totals, invalid = _metadata_totals(metadata)
    events = CursorEventBatch()
    if "stream_usage" in metadata:
        try:
            events = _metadata_events(metadata)
        except Exception:
            events.invalid = True
    if events.parts:
        draft.extra["cursor_events"] = events.parts
    independent: tuple[ProviderNativeUsage, NormalizedUsage] | None = None
    union: dict[str, ProviderNativeUsage] = {}
    if events.parts:
        try:
            union, native, normalized = cursor_event_union({}, events.parts)
            independent = (native, normalized)
        except ValueError:
            events.conflict = True
    conflict = events.conflict or len(totals) > 1
    if (
        independent is not None
        and len(totals) == 1
        and (
            not cursor_extends(independent[0], totals[0][0], promote=True)
            or not cursor_reasoning_fits(union, totals[0][0])
        )
    ):
        conflict = True
    if conflict:
        draft.classification = "conflict"
        draft.diagnostics.append("conflicting_cursor_usage_evidence")
        draft.exclusion_causes.append("integrity_conflict")
        draft.correctable = False
        if independent is not None:
            draft.corrected = amount_from_normalized(independent[1])
            return independent
        draft.corrected = empty_amount()
        return None
    if events.invalid or (invalid and not totals and not events.parts):
        draft.diagnostics.append("invalid_cursor_usage_evidence")
        if draft.original.total_tokens is None and not totals and not events.parts:
            draft.classification = "unknown"
            draft.corrected = empty_amount()
            draft.correctable = False
            return None
    sdk: tuple[ProviderNativeUsage, NormalizedUsage] | None = None
    if independent is not None:
        sdk = independent
        if len(totals) == 1:
            sdk = totals[0]
        elif draft.classification not in {"conflict", "unknown"}:
            draft.classification = "partial"
    elif len(totals) == 1:
        sdk = totals[0]
    elif invalid:
        draft.diagnostics.append("invalid_cursor_usage_evidence")
        if draft.original.total_tokens is None:
            draft.classification = "unknown"
            draft.corrected = empty_amount()
            draft.correctable = False
        return None
    if sdk is not None and (events.invalid or invalid) and draft.classification != "conflict":
        draft.classification = "partial"
        if "invalid_cursor_usage_evidence" not in draft.diagnostics:
            draft.diagnostics.append("invalid_cursor_usage_evidence")
    return sdk
