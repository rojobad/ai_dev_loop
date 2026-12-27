"""Read-only, evidence-authenticated token-usage aggregation."""

from __future__ import annotations

import json
import sqlite3
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, cast

from pydantic import ValidationError

from ai_dev_loop.integration_api.process_output_auth import (
    ProcessOutputIntegrityError,
    authenticate_process_attempt,
)
from ai_dev_loop.scheduler.application.contracts import (
    SchedulerEngineError,
    SchedulerEngineErrorKind,
    usage_statistics_corrupt,
)
from ai_dev_loop.scheduler.application.cursor_usage import (
    sdk_event_parts,
    unsent_preflight,
    verify_sdk_usage,
)
from ai_dev_loop.scheduler.application.token_usage_capture import MAX_USAGE_OBSERVATION_BYTES
from ai_dev_loop.scheduler.domain.codex_contract import (
    CODEX_ATTEMPT_EFFECT_KINDS,
    IMPLEMENTER_ATTEMPT_EFFECT_KINDS,
    MAX_CODEX_EVENTS_ARTIFACT_BYTES,
)
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, CodexRevision, EffectiveUsage
from ai_dev_loop.scheduler.domain.cursor_contract import (
    MAX_CURSOR_EVENTS_ARTIFACT_BYTES,
    RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND,
    RUN_CURSOR_TURN_EFFECT_KIND,
)
from ai_dev_loop.scheduler.domain.token_usage import (
    CursorEvidence,
    NormalizedUsage,
    ProviderNativeUsage,
    RunUsageReport,
    SequenceUsageReport,
    UsageBreakdown,
    UsageCategoryAggregate,
    UsageCoverage,
    UsageObservationV1,
    UsageScopeReport,
    normalize_codex_usage,
    usage_observation_id,
)
from ai_dev_loop.scheduler.domain.usage_facts import (
    UsageFactPayloadV1,
    UsageObservationCountersV1,
    canonical_sha256,
)
from ai_dev_loop.scheduler.infrastructure.codex_usage import evidence_digests, historical, selected
from ai_dev_loop.scheduler.infrastructure.paths import (
    default_artifact_root,
    default_engine_db_path,
)
from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
    ReadOnlyProtectedArtifactStore,
)
from ai_dev_loop.scheduler.infrastructure.sqlite_store import (
    CODEX_USAGE_SCHEMA_VERSION,
    SqliteSchedulerStore,
)
from ai_dev_loop.scheduler.infrastructure.usage_publication import (
    load_active_publication,
    published_contribution,
)

_INFERENCE_EFFECTS = frozenset(
    {RUN_CURSOR_TURN_EFFECT_KIND} | CODEX_ATTEMPT_EFFECT_KINDS | IMPLEMENTER_ATTEMPT_EFFECT_KINDS
)
_SOURCE_ARTIFACT_READ_LIMIT = max(MAX_CURSOR_EVENTS_ARTIFACT_BYTES, MAX_CODEX_EVENTS_ARTIFACT_BYTES)
_CONFIGURED_MODEL_MAX_CODE_POINTS = 256


class TokenUsageScopeLimit(Exception):
    """Direct usage collection exceeded its attempt or deadline boundary."""


@dataclass(frozen=True)
class DirectUsageAttempt:
    run_id: str
    attempt_id: str
    provider: Literal["cursor", "codex"]
    role: Literal["implementer", "reviewer"]
    stage: Literal["initial", "correction", "review"]
    configured_model: str | None
    observations: tuple[EffectiveUsage, ...]
    state: Literal["complete", "partial", "unknown"]


@dataclass(frozen=True)
class DirectUsageEvidence:
    attempts: tuple[DirectUsageAttempt, ...]
    unattributed_attempts: int
    diagnostics: tuple[str, ...]


def configured_model_from_invocation(
    provider: Literal["cursor", "codex"],
    role: Literal["implementer", "reviewer"],
    invocation: dict[str, object],
) -> str | None:
    """Return the invocation's configured model, or None when it was not recorded."""

    if provider == "cursor":
        raw = invocation.get("cursor_model")
    elif role == "implementer":
        raw = invocation.get("model")
    else:
        raw = invocation.get("review_model")
    if not isinstance(raw, str) or isinstance(raw, bool):
        return None
    if any(unicodedata.category(character) == "Cc" for character in raw):
        return None
    text = raw.strip()
    if not text or len(text) > _CONFIGURED_MODEL_MAX_CODE_POINTS:
        return None
    return text


def _checkpoint(checkpoint: Callable[[], None] | None) -> None:
    if checkpoint is not None:
        checkpoint()


_NORMALIZED_CATEGORIES = tuple(NormalizedUsage.model_fields)
_NATIVE_CATEGORIES = {
    "cursor": (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "total_tokens",
        "reasoning_tokens",
    ),
    "codex": (
        "input_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
        "total_tokens",
    ),
}


@dataclass(frozen=True)
class _Attempt:
    run_id: str
    attempt_id: str
    dispatch_id: str
    provider: Literal["cursor", "codex"]
    role: Literal["implementer", "reviewer"]
    stage: Literal["initial", "correction", "review"]
    configured_model: str | None
    outcome: dict[str, object] | None


def _rows(conn: sqlite3.Connection, run_id: str) -> tuple[sqlite3.Row, ...]:
    rows = conn.execute(
        """
        SELECT attempt.*, effect.effect_kind
        FROM scheduler_attempts AS attempt
        JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
        WHERE attempt.run_id = ?
        ORDER BY attempt.created_at, attempt.attempt_id
        """,
        (run_id,),
    ).fetchall()
    return tuple(cast(sqlite3.Row, row) for row in rows)


def _attempt_from_authenticated(
    row: sqlite3.Row,
    invocation: dict[str, object],
    outcome: dict[str, object] | None,
    *,
    effect_kind: str | None = None,
) -> _Attempt | None:
    effect = effect_kind if effect_kind is not None else str(row["effect_kind"])
    if effect not in _INFERENCE_EFFECTS:
        return None
    if effect == RUN_CURSOR_TURN_EFFECT_KIND and outcome is not None and unsent_preflight(outcome):
        return None
    attempt_id = str(row["attempt_id"])
    run_id = str(row["run_id"])
    dispatch_id = str(row["dispatch_id"])
    if effect == RUN_CURSOR_TURN_EFFECT_KIND:
        raw_iteration = invocation.get("iteration")
        if isinstance(raw_iteration, bool) or not isinstance(raw_iteration, int):
            raise ProcessOutputIntegrityError("Cursor usage invocation iteration invalid")
        return _Attempt(
            run_id=run_id,
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            provider="cursor",
            role="implementer",
            stage="initial" if raw_iteration == 1 else "correction",
            configured_model=configured_model_from_invocation("cursor", "implementer", invocation),
            outcome=outcome,
        )
    if effect in IMPLEMENTER_ATTEMPT_EFFECT_KINDS:
        turn = invocation.get("turn")
        if turn not in {"initial", "correction"}:
            raise ProcessOutputIntegrityError("Codex implementer turn invalid")
        return _Attempt(
            run_id=run_id,
            attempt_id=attempt_id,
            dispatch_id=dispatch_id,
            provider="codex",
            role="implementer",
            stage=cast(Literal["initial", "correction"], turn),
            configured_model=configured_model_from_invocation("codex", "implementer", invocation),
            outcome=outcome,
        )
    return _Attempt(
        run_id=run_id,
        attempt_id=attempt_id,
        dispatch_id=dispatch_id,
        provider="codex",
        role="reviewer",
        stage="review",
        configured_model=configured_model_from_invocation("codex", "reviewer", invocation),
        outcome=outcome,
    )


def _load_published_observations(
    *,
    event_parts: CursorEvidence | None = None,
    artifacts: ReadOnlyProtectedArtifactStore,
    publisher: _Attempt | None,
    publisher_attempt_id: str,
    publisher_effect_kind: str,
    publisher_invocation: dict[str, object],
    run_id: str,
    outcome: dict[str, object],
    attempts: dict[str, _Attempt],
    diagnostics: list[str],
    checkpoint: Callable[[], None] | None = None,
) -> tuple[list[UsageObservationV1], set[str]]:
    observations: list[UsageObservationV1] = []
    logical_attempt_id: str | None = publisher.attempt_id if publisher is not None else None
    if logical_attempt_id is None and publisher_effect_kind == RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND:
        source_attempt_id = publisher_invocation.get("source_attempt_id")
        if isinstance(source_attempt_id, str) and source_attempt_id in attempts:
            logical_attempt_id = source_attempt_id
    incomplete_attempts: set[str] = set()
    raw_bindings = outcome.get("usage_observations", [])
    if not isinstance(raw_bindings, list):
        diagnostics.append("invalid_usage_observation_bindings")
        if logical_attempt_id is not None:
            incomplete_attempts.add(logical_attempt_id)
        return observations, incomplete_attempts
    for raw in raw_bindings:
        if not isinstance(raw, dict):
            diagnostics.append("invalid_usage_observation_binding")
            if logical_attempt_id is not None:
                incomplete_attempts.add(logical_attempt_id)
            continue
        path = raw.get("path")
        digest = raw.get("sha256")
        if not isinstance(path, str) or not isinstance(digest, str):
            diagnostics.append("invalid_usage_observation_binding")
            if logical_attempt_id is not None:
                incomplete_attempts.add(logical_attempt_id)
            continue
        _checkpoint(checkpoint)
        try:
            data = artifacts.read_verified_bytes(
                run_id,
                path,
                expected_sha256=digest,
                max_bytes=MAX_USAGE_OBSERVATION_BYTES,
            )
            observation = UsageObservationV1.model_validate_json(data)
            logical = attempts.get(observation.scheduler_attempt_id)
            if logical is None:
                raise ValueError("usage observation has no authenticated inference attempt")
            if observation.publisher_attempt_id != publisher_attempt_id and not (
                publisher_effect_kind == RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND
                and publisher_invocation.get("source_attempt_id")
                == observation.scheduler_attempt_id
            ):
                raise ValueError("usage observation publisher mismatch")
            if observation.run_id != run_id:
                raise ValueError("usage observation run mismatch")
            if (
                observation.provider != logical.provider
                or observation.role != logical.role
                or observation.stage != logical.stage
                or observation.source_dispatch_id != logical.dispatch_id
            ):
                raise ValueError("usage observation attribution mismatch")
        except Exception:
            diagnostics.append("usage_observation_integrity_error")
            if logical_attempt_id is not None:
                incomplete_attempts.add(logical_attempt_id)
            continue
        _checkpoint(checkpoint)
        try:
            source = artifacts.read_verified_bytes(
                run_id,
                observation.source_artifact_path,
                expected_sha256=observation.source_artifact_sha256,
                max_bytes=_SOURCE_ARTIFACT_READ_LIMIT,
            )
            if (
                observation.provider == "cursor"
                and publisher_invocation.get("runtime") == "sdk-local"
            ):
                verify_sdk_usage(
                    artifacts, observation, publisher_invocation, outcome, source, digest
                )
                if event_parts is not None:
                    sdk_event_parts(json.loads(source), observation, event_parts)
        except Exception:
            diagnostics.append("usage_observation_integrity_error")
            if logical_attempt_id is not None:
                incomplete_attempts.add(logical_attempt_id)
            continue
        observations.append(observation)
    return observations, incomplete_attempts


def _historical_codex_observations(
    *,
    artifacts: ReadOnlyProtectedArtifactStore,
    attempt: _Attempt,
    diagnostics: list[str],
    checkpoint: Callable[[], None] | None = None,
) -> tuple[list[UsageObservationV1], bool | None]:
    outcome = attempt.outcome
    if outcome is None:
        return [], None
    path = outcome.get("events_path")
    digest = outcome.get("events_sha256")
    if not isinstance(path, str) or not isinstance(digest, str) or not digest:
        return [], None
    _checkpoint(checkpoint)
    try:
        data = artifacts.read_verified_bytes(
            attempt.run_id,
            path,
            expected_sha256=digest,
            max_bytes=_SOURCE_ARTIFACT_READ_LIMIT,
        )
        text = data.decode("utf-8")
    except Exception:
        diagnostics.append("historical_codex_usage_source_invalid")
        return [], False
    parsed: list[tuple[int, ProviderNativeUsage, NormalizedUsage]] = []
    ordinal = 0
    # Older captures may only have a combined truncation flag.
    stdout_truncated = outcome.get("stdout_truncated")
    if "stdout_truncated" in outcome:
        stream_complete = stdout_truncated is False
    else:
        stream_complete = not (
            outcome.get("review_output_truncated") or outcome.get("output_incomplete")
        )
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") != "turn.completed":
            continue
        ordinal += 1
        if event.get("usage") is None:
            diagnostics.append(f"missing_historical_codex_usage_turn_{ordinal}")
            continue
        try:
            native, normalized = normalize_codex_usage(event["usage"])
            parsed.append((ordinal, native, normalized))
        except Exception:
            diagnostics.append(f"invalid_historical_codex_usage_turn_{ordinal}")
    contribution_complete = stream_complete and ordinal > 0 and ordinal == len(parsed)
    observations: list[UsageObservationV1] = []
    for event_ordinal, native, normalized in parsed:
        native_key = str(event_ordinal)
        observations.append(
            UsageObservationV1(
                observation_id=usage_observation_id(
                    provider="codex",
                    role=attempt.role,
                    scheduler_attempt_id=attempt.attempt_id,
                    native_key=native_key,
                ),
                run_id=attempt.run_id,
                provider="codex",
                role=attempt.role,
                stage=attempt.stage,
                scheduler_attempt_id=attempt.attempt_id,
                publisher_attempt_id=attempt.attempt_id,
                source_dispatch_id=attempt.dispatch_id,
                native_key=native_key,
                source_artifact_path=path,
                source_artifact_sha256=digest,
                source_format="codex-exec-jsonl-v1",
                source_event_ordinal=event_ordinal,
                capture_complete=contribution_complete,
                availability="known" if contribution_complete else "partial",
                native=native,
                normalized=normalized,
            )
        )
    return observations, contribution_complete


def _published_contribution_complete(outcome: dict[str, object] | None) -> bool | None:
    if outcome is None:
        return None
    capture = outcome.get("usage_capture")
    if not isinstance(capture, dict):
        return None
    complete = capture.get("contribution_complete")
    completed = capture.get("completed_contributions")
    observed = capture.get("observed_contributions")
    if (
        not isinstance(complete, bool)
        or isinstance(completed, bool)
        or not isinstance(completed, int)
        or completed < 0
        or isinstance(observed, bool)
        or not isinstance(observed, int)
        or observed < 0
        or observed > completed
    ):
        return False
    return complete


def _coverage(
    inference_attempts: int,
    known_attempts: int,
    partial_attempts: int,
) -> UsageCoverage:
    if inference_attempts == 0:
        return "not_applicable"
    if known_attempts == inference_attempts:
        return "complete"
    if known_attempts or partial_attempts:
        return "partial"
    return "unknown"


def _category(
    values: list[int | None],
    *,
    inference_attempts: int,
    complete_attempts: int,
) -> UsageCategoryAggregate:
    known = [value for value in values if value is not None]
    if inference_attempts == 0:
        coverage: UsageCoverage = "not_applicable"
    elif complete_attempts == inference_attempts:
        coverage = "complete"
    elif known:
        coverage = "partial"
    else:
        coverage = "unknown"
    return UsageCategoryAggregate(
        known_total=sum(known) if known else None,
        known_observations=len(known),
        observation_count=len(values),
        coverage=coverage,
    )


def _aggregate_scope(
    *,
    scope: Literal["direct", "recovery_lineage", "sequence"],
    run_ids: tuple[str, ...],
    attempts: dict[str, _Attempt],
    observations: dict[str, list[EffectiveUsage]],
    diagnostics: list[str],
    attempt_completeness: dict[str, bool] | None = None,
    unattributed_attempts: int = 0,
) -> UsageScopeReport:
    attempt_completeness = attempt_completeness or {}
    groups: dict[tuple[str, str, str], list[_Attempt]] = {}
    for attempt in attempts.values():
        groups.setdefault((attempt.provider, attempt.role, attempt.stage), []).append(attempt)
    breakdowns: list[UsageBreakdown] = []
    for (provider, role, stage), grouped in sorted(groups.items()):
        complete_count = 0
        partial_count = 0
        unknown_count = 0
        all_observations: list[EffectiveUsage] = []
        for attempt in grouped:
            items = observations.get(attempt.attempt_id, [])
            all_observations.extend(items)
            if not items:
                unknown_count += 1
            elif not attempt_completeness.get(
                attempt.attempt_id,
                all(item.availability == "known" for item in items),
            ):
                partial_count += 1
            else:
                complete_count += 1
        normalized_categories = {
            name: _category(
                [getattr(item.normalized, name) for item in all_observations],
                inference_attempts=len(grouped),
                complete_attempts=sum(
                    1
                    for attempt in grouped
                    if (items := observations.get(attempt.attempt_id, []))
                    and attempt_completeness.get(
                        attempt.attempt_id,
                        all(item.availability == "known" for item in items),
                    )
                    and all(
                        item.availability == "known" and getattr(item.normalized, name) is not None
                        for item in items
                    )
                ),
            )
            for name in _NORMALIZED_CATEGORIES
        }
        native_categories = {
            name: _category(
                [getattr(item.native, name) for item in all_observations],
                inference_attempts=len(grouped),
                complete_attempts=sum(
                    1
                    for attempt in grouped
                    if (items := observations.get(attempt.attempt_id, []))
                    and attempt_completeness.get(
                        attempt.attempt_id,
                        all(item.availability == "known" for item in items),
                    )
                    and all(
                        item.availability == "known" and getattr(item.native, name) is not None
                        for item in items
                    )
                ),
            )
            for name in _NATIVE_CATEGORIES[provider]
        }
        totals = [item.normalized.total_tokens for item in all_observations]
        breakdowns.append(
            UsageBreakdown(
                provider=cast(Literal["cursor", "codex"], provider),
                role=cast(Literal["implementer", "reviewer"], role),
                stage=cast(Literal["initial", "correction", "review"], stage),
                known_total_tokens=sum(totals) if totals else None,
                inference_attempts=len(grouped),
                known_attempts=complete_count,
                partial_attempts=partial_count,
                unknown_attempts=unknown_count,
                coverage=_coverage(len(grouped), complete_count, partial_count),
                categories=normalized_categories,
                native_categories=native_categories,
            )
        )
    inference_attempts = len(attempts) + unattributed_attempts
    known_attempts = sum(item.known_attempts for item in breakdowns)
    partial_attempts = sum(item.partial_attempts for item in breakdowns)
    unknown_attempts = sum(item.unknown_attempts for item in breakdowns) + unattributed_attempts
    totals = [
        observation.normalized.total_tokens
        for items in observations.values()
        for observation in items
    ]
    return UsageScopeReport(
        scope=scope,
        run_ids=run_ids,
        known_total_tokens=sum(totals) if totals else None,
        inference_attempts=inference_attempts,
        known_attempts=known_attempts,
        partial_attempts=partial_attempts,
        unknown_attempts=unknown_attempts,
        coverage=_coverage(inference_attempts, known_attempts, partial_attempts),
        breakdowns=tuple(breakdowns),
        diagnostics=tuple(sorted(set(diagnostics))),
    )


def _validated_fact_payload(row: sqlite3.Row) -> UsageFactPayloadV1:
    try:
        payload = UsageFactPayloadV1.model_validate_json(str(row["fact_payload"]))
        if canonical_sha256(payload.model_dump(mode="json")) != str(row["payload_sha256"]):
            raise ValueError("usage fact digest mismatch")
        if json.loads(str(row["diagnostic_codes"])) != list(payload.diagnostic_codes):
            raise ValueError("usage fact diagnostics mismatch")
    except (ValidationError, ValueError, json.JSONDecodeError, TypeError) as exc:
        raise usage_statistics_corrupt() from exc
    return payload


def _observation_publishers(
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    fact_publisher_id: str,
) -> set[str]:
    """Publishers that may own a fact's committed observations."""

    allowed = {attempt_id, fact_publisher_id}
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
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


def _validated_observations(
    conn: sqlite3.Connection,
    attempt_id: str,
    observation_ids: tuple[str, ...],
    *,
    run_id: str,
    publisher_attempt_id: str,
    provider: str,
    role: str,
    stage: str,
    codex_fact: sqlite3.Row | None = None,
) -> tuple[UsageObservationV1, ...]:
    """Load only the fact's committed observation ids, in that order."""

    loaded: list[UsageObservationV1] = []
    for observation_id in observation_ids:
        row = conn.execute(
            """
            SELECT * FROM scheduler_usage_observations
            WHERE observation_id = ?
            """,
            (observation_id,),
        ).fetchone()
        if row is None:
            raise usage_statistics_corrupt()
        if codex_fact is not None and (
            row["completion_fence_id"] != codex_fact["completion_fence_id"]
            or row["binding_sha256"] != codex_fact["binding_sha256"]
            or row["binding_kind"] != "completion_envelope"
            or codex_fact["binding_kind"] != "completion_envelope"
        ):
            raise usage_statistics_corrupt()
        if str(row["publisher_attempt_id"]) not in _observation_publishers(
            conn,
            attempt_id=attempt_id,
            fact_publisher_id=publisher_attempt_id,
        ):
            raise usage_statistics_corrupt()
        if (
            str(row["logical_attempt_id"]) != attempt_id
            or str(row["run_id"]) != run_id
            or str(row["provider"]) != provider
            or str(row["role"]) != role
            or str(row["stage"]) != stage
        ):
            raise usage_statistics_corrupt()
        try:
            native = ProviderNativeUsage.model_validate_json(str(row["native_payload"]))
            normalized = NormalizedUsage.model_validate_json(str(row["normalized_payload"]))
            offsets = json.loads(str(row["source_event_offsets"]))
            if not isinstance(offsets, list) or any(not isinstance(item, str) for item in offsets):
                raise ValueError("usage observation offsets are invalid")
            row_provider = str(row["provider"])
            row_role = str(row["role"])
            row_stage = str(row["stage"])
            if row_provider not in {"cursor", "codex"} or row_role not in {
                "implementer",
                "reviewer",
            }:
                raise ValueError("usage observation attribution is invalid")
            if row_stage not in {"initial", "correction", "review"}:
                raise ValueError("usage observation stage is invalid")
            availability = str(row["availability"])
            if availability not in {"known", "partial"}:
                raise ValueError("usage observation availability is invalid")
            observation = UsageObservationV1(
                observation_id=str(row["observation_id"]),
                run_id=str(row["run_id"]),
                provider=cast(Literal["cursor", "codex"], row_provider),
                role=cast(Literal["implementer", "reviewer"], row_role),
                stage=cast(Literal["initial", "correction", "review"], row_stage),
                scheduler_attempt_id=str(row["logical_attempt_id"]),
                publisher_attempt_id=str(row["publisher_attempt_id"]),
                source_dispatch_id=str(row["source_dispatch_id"]),
                native_key=str(row["native_key"]),
                source_artifact_path=str(row["source_relative_path"]),
                source_artifact_sha256=str(row["source_digest"]),
                source_format=str(row["source_format"]),
                source_event_ordinal=int(row["source_event_ordinal"]),
                source_event_offsets=tuple(offsets),
                capture_complete=bool(int(row["capture_complete"])),
                availability=cast(Literal["known", "partial"], availability),
                native=native,
                normalized=normalized,
            )
            counters = UsageObservationCountersV1(
                observation_id=observation.observation_id,
                availability=observation.availability,
                capture_complete=observation.capture_complete,
                native=native,
                normalized=normalized,
            )
            if canonical_sha256(counters.semantic_payload()) != str(row["payload_sha256"]):
                raise ValueError("usage observation digest mismatch")
            if observation.scheduler_attempt_id != attempt_id:
                raise ValueError("usage observation attempt mismatch")
        except (ValidationError, ValueError, json.JSONDecodeError, TypeError) as exc:
            raise usage_statistics_corrupt() from exc
        loaded.append(observation)
    return tuple(loaded)


def _validated_codex_selection(
    conn: sqlite3.Connection,
    attempt: sqlite3.Row,
    fact: sqlite3.Row,
    payload: UsageFactPayloadV1,
    loaded: tuple[UsageObservationV1, ...],
) -> tuple[CodexBoundary, CodexRevision] | None:
    """Validate the same SQLite evidence for public reads and backfill readiness."""
    selection = selected(conn, attempt["attempt_id"])
    if selection is None or (not loaded and not selection[0].rollout):
        return selection
    bound, revision = selection
    # A rejected incoming publication can have a different envelope. The
    # committed observations must still agree with the original fact and boundary.
    if (
        bound.attempt_id != payload.logical_attempt_id
        or bound.run_id != attempt["run_id"]
        or bound.run_id != payload.run_id
        or bound.dispatch_id != attempt["dispatch_id"]
        or (
            bound.fence != attempt["completion_fence_id"]
            and not (
                bound.rollout
                and not bound.envelope
                and bound.fence is None
                and payload.terminal_status == "uncertain"
                and attempt["status"] == "cancelled"
            )
        )
        or bound.fence != fact["completion_fence_id"]
        or (
            (bound.rollout or bound.fallback_task)
            and bound.launch_digest != attempt["launch_intent_sha256"]
        )
        or (bound.envelope is not None and bound.envelope != fact["binding_sha256"])
        or (
            bound.envelope is None
            and (
                not bound.rollout
                or bound.bootstrap
                or fact["binding_kind"] != "ledger_attempt"
                or attempt["status"] not in ("cancelled", "uncertain")
            )
        )
        or (
            payload.settlement_status != "conflict"
            and bound.envelope != attempt["completion_envelope_sha256"]
        )
        or (payload.settlement_status == "settled" and bound.fact_digest != fact["payload_sha256"])
        or bound.role != payload.role
        or bound.stage != payload.stage
        or not set(evidence_digests(loaded)) <= set(bound.evidence_digests)
    ):
        raise usage_statistics_corrupt()
    # A v1 debt may retain a verified subset of independent turns only.
    if bound.observations != payload.observation_ids and not (
        payload.settlement_status == "debt"
        and bound.scope == "turn"
        and revision.contribution
        and set(payload.observation_ids) < set(bound.observations)
    ):
        raise usage_statistics_corrupt()
    return selection


def _published_attempt(ledger: sqlite3.Row, row: sqlite3.Row) -> _Attempt | None:
    classification = str(row["classification"])
    if classification == "not_applicable" or int(row["inference"]) == 0:
        return None
    provider = row["provider"]
    role = row["role"]
    stage = row["stage"]
    if provider not in {"cursor", "codex"} or role not in {"implementer", "reviewer"}:
        raise usage_statistics_corrupt()
    if stage not in {"initial", "correction", "review"}:
        raise usage_statistics_corrupt()
    return _Attempt(
        run_id=str(row["run_id"]),
        attempt_id=str(row["attempt_id"]),
        dispatch_id=str(ledger["dispatch_id"]),
        provider=cast(Literal["cursor", "codex"], provider),
        role=cast(Literal["implementer", "reviewer"], role),
        stage=cast(Literal["initial", "correction", "review"], stage),
        configured_model=None if row["configured_model"] is None else str(row["configured_model"]),
        outcome=None,
    )


def _ledger_attempt(row: sqlite3.Row) -> _Attempt | None:
    """Attribute an attempt from the ledger effect without opening artifacts."""

    effect_kind = str(row["effect_kind"])
    if effect_kind not in _INFERENCE_EFFECTS:
        return None
    provider: Literal["cursor", "codex"]
    role: Literal["implementer", "reviewer"]
    stage: Literal["initial", "correction", "review"]
    if effect_kind in CODEX_ATTEMPT_EFFECT_KINDS:
        provider, role, stage = "codex", "reviewer", "review"
    elif effect_kind in IMPLEMENTER_ATTEMPT_EFFECT_KINDS:
        provider, role = "codex", "implementer"
        stage = "initial"
        try:
            payload = json.loads(str(row["effect_payload"]))
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and payload.get("turn") in {"initial", "correction"}:
            stage = cast(Literal["initial", "correction"], payload["turn"])
    else:
        provider, role = "cursor", "implementer"
        stage = "initial"
        try:
            payload = json.loads(str(row["effect_payload"]))
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            iteration = payload.get("iteration")
            if isinstance(iteration, int) and not isinstance(iteration, bool) and iteration > 1:
                stage = "correction"
    return _Attempt(
        run_id=str(row["run_id"]),
        attempt_id=str(row["attempt_id"]),
        dispatch_id=str(row["dispatch_id"]),
        provider=provider,
        role=role,
        stage=stage,
        configured_model=None,
        outcome=None,
    )


class TokenUsageReadService:
    """Projects usage without migrations, backfills, provider runtimes, or auth calls."""

    def __init__(
        self,
        store: SqliteSchedulerStore,
        *,
        artifact_root: Path | None = None,
    ) -> None:
        self.store = store
        self.artifacts = ReadOnlyProtectedArtifactStore(artifact_root or default_artifact_root())

    def _run_ids_with_ancestors(self, conn: sqlite3.Connection, run_id: str) -> tuple[str, ...]:
        seen: set[str] = set()
        pending = [run_id]
        relations = (
            ("scheduler_review_recovery_successors", None),
            ("scheduler_cursor_initial_recoveries", "ready"),
            ("scheduler_codex_implementer_recoveries", "ready"),
        )
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            for table, required_status in relations:
                if not self.store.schema_has_table(conn, table):
                    continue
                sql = f"SELECT source_run_id FROM {table} WHERE successor_run_id = ?"  # noqa: S608
                params: tuple[object, ...] = (current,)
                if required_status is not None:
                    sql += " AND status = ?"
                    params = (current, required_status)
                row = conn.execute(sql, params).fetchone()
                if row is not None:
                    pending.append(str(row["source_run_id"]))
        return tuple(sorted(seen))

    def _sequence_run_ids(self, conn: sqlite3.Connection, sequence_id: str) -> tuple[str, ...]:
        if not self.store.schema_has_table(conn, "scheduler_sequences"):
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.SCHEMA, "sequence usage is unavailable"
            )
        exists = conn.execute(
            "SELECT 1 FROM scheduler_sequences WHERE sequence_id = ?", (sequence_id,)
        ).fetchone()
        if exists is None:
            raise SchedulerEngineError(SchedulerEngineErrorKind.NOT_FOUND, "sequence not found")
        if self.store.schema_has_table(conn, "scheduler_sequence_run_attempts"):
            rows = conn.execute(
                """
                SELECT DISTINCT run_id FROM scheduler_sequence_run_attempts
                WHERE sequence_id = ? ORDER BY run_id
                """,
                (sequence_id,),
            ).fetchall()
            return tuple(str(row["run_id"]) for row in rows)
        rows = conn.execute(
            """
            SELECT run_id FROM scheduler_runs
            WHERE json_extract(state_payload, '$.context.sequence.sequence_id') = ?
            ORDER BY run_id
            """,
            (sequence_id,),
        ).fetchall()
        return tuple(str(row["run_id"]) for row in rows)

    def _collect(
        self,
        conn: sqlite3.Connection,
        run_ids: tuple[str, ...],
        *,
        checkpoint: Callable[[], None] | None = None,
    ) -> tuple[
        dict[str, _Attempt],
        dict[str, list[EffectiveUsage]],
        dict[str, bool],
        int,
        list[str],
    ]:
        if self.store.schema_supports_usage_statistics(conn):
            return self._collect_from_facts(conn, run_ids, checkpoint=checkpoint)
        return self._collect_from_artifacts(conn, run_ids, checkpoint=checkpoint)

    def _collect_from_facts(
        self,
        conn: sqlite3.Connection,
        run_ids: tuple[str, ...],
        *,
        checkpoint: Callable[[], None] | None = None,
    ) -> tuple[
        dict[str, _Attempt],
        dict[str, list[EffectiveUsage]],
        dict[str, bool],
        int,
        list[str],
    ]:
        """Project imported facts. This path does not open source artifacts."""

        attempts: dict[str, _Attempt] = {}
        observations: dict[str, list[EffectiveUsage]] = {}
        completeness: dict[str, bool] = {}
        diagnostics: list[str] = []
        unattributed = 0
        modern = self.store._user_version(conn) >= CODEX_USAGE_SCHEMA_VERSION
        published = load_active_publication(
            conn,
            run_ids=run_ids,
            checkpoint=None if checkpoint is None else lambda: _checkpoint(checkpoint),
        )
        published_items = {} if published is None else published[1]
        legacy_ids: set[str] = set()
        corrected = False
        for run_id in run_ids:
            _checkpoint(checkpoint)
            rows = conn.execute(
                """
                SELECT attempt.attempt_id, attempt.run_id, attempt.dispatch_id, attempt.status,
                       attempt.completion_fence_id, attempt.completion_envelope_sha256,attempt.launch_intent_sha256,
                       effect.effect_kind, effect.effect_payload
                FROM scheduler_attempts AS attempt
                JOIN scheduler_effects AS effect
                  ON effect.dispatch_id = attempt.dispatch_id
                WHERE attempt.run_id = ?
                ORDER BY attempt.created_at, attempt.attempt_id
                """,
                (run_id,),
            ).fetchall()
            for row in rows:
                effect_kind = str(row["effect_kind"])
                if effect_kind not in _INFERENCE_EFFECTS:
                    continue
                _checkpoint(checkpoint)
                attempt_id = str(row["attempt_id"])
                if effect_kind != RUN_CURSOR_TURN_EFFECT_KIND:
                    if attempt_id in published_items:
                        corrected = True
                    elif not modern or historical(conn, attempt_id):
                        legacy_ids.add(attempt_id)
                    else:
                        corrected = True
                fact = self.store.get_usage_attempt_fact(conn, attempt_id)
                if fact is None:
                    published_row = published_items.get(attempt_id)
                    if published_row is not None:
                        projected = _published_attempt(row, published_row)
                        if projected is None:
                            continue
                        attempts[attempt_id] = projected
                        completeness[attempt_id] = False
                        continue
                    if str(row["status"]) not in {
                        "completed",
                        "failed",
                        "cancelled",
                        "uncertain",
                    }:
                        active = _ledger_attempt(row)
                        if active is None:
                            unattributed += 1
                        else:
                            attempts[attempt_id] = active
                            completeness[attempt_id] = False
                        diagnostics.append("usage_attempt_active")
                        continue
                    projected = _ledger_attempt(row)
                    if projected is None:
                        unattributed += 1
                    else:
                        attempts[attempt_id] = projected
                        completeness[attempt_id] = False
                    diagnostics.append("backfill_required")
                    continue
                payload = _validated_fact_payload(fact)
                if payload.logical_attempt_id != attempt_id or payload.run_id != run_id:
                    raise usage_statistics_corrupt()
                if payload.coverage == "not_applicable":
                    continue
                loaded = (
                    ()
                    if payload.settlement_status == "pending"
                    else _validated_observations(
                        conn,
                        attempt_id,
                        payload.observation_ids,
                        run_id=run_id,
                        publisher_attempt_id=str(fact["publisher_attempt_id"]),
                        provider=payload.provider,
                        role=payload.role,
                        stage=payload.stage,
                        codex_fact=fact
                        if payload.provider == "codex" and attempt_id not in legacy_ids
                        else None,
                    )
                )
                if payload.coverage == "complete" and not loaded:
                    raise usage_statistics_corrupt()
                attempts[attempt_id] = _Attempt(
                    run_id=run_id,
                    attempt_id=attempt_id,
                    dispatch_id=str(fact["source_dispatch_id"]),
                    provider=payload.provider,
                    role=payload.role,
                    stage=payload.stage,
                    configured_model=payload.configured_model,
                    outcome=None,
                )
                diagnostics.extend(payload.diagnostic_codes)
                if (
                    payload.provider == "codex"
                    and attempt_id not in legacy_ids
                    and payload.settlement_status != "pending"
                ):
                    selection = _validated_codex_selection(conn, row, fact, payload, loaded)
                    if selection is None:
                        diagnostics.append("codex_attribution_missing")
                        completeness[attempt_id] = False
                        continue
                    bound, revision = selection
                    if not loaded and not bound.rollout:
                        diagnostics.append(revision.diagnostic or "codex_missing_boundary")
                        completeness[attempt_id] = False
                        continue
                    if bound.observations != payload.observation_ids:
                        # Only the verified independent-turn subset can reach here.
                        observations[attempt_id] = list(loaded)
                        completeness[attempt_id] = False
                        continue
                    if revision.diagnostic:
                        diagnostics.append(revision.diagnostic)
                    if revision.contribution is not None:
                        observations[attempt_id] = [revision.contribution]
                    completeness[attempt_id] = revision.coverage == "complete"
                    continue
                if loaded:
                    observations[attempt_id] = list(loaded)
                if payload.settlement_status == "pending":
                    diagnostics.append("usage_statistics_pending")
                    completeness[attempt_id] = False
                elif payload.coverage == "complete" and payload.settlement_status in {
                    "settled",
                    "conflict",
                }:
                    completeness[attempt_id] = all(item.availability == "known" for item in loaded)
                else:
                    completeness[attempt_id] = False
        if published_items:
            diagnostics.append("history_publication_v1")
            for attempt_id, row in published_items.items():
                classification = str(row["classification"])
                if classification == "not_applicable" or int(row["inference"]) == 0:
                    attempts.pop(attempt_id, None)
                    observations.pop(attempt_id, None)
                    completeness.pop(attempt_id, None)
                    continue
                if attempt_id not in attempts:
                    continue
                current = attempts[attempt_id]
                provider = row["provider"]
                role = row["role"]
                stage = row["stage"]
                if (
                    provider in {"cursor", "codex"}
                    and role
                    in {
                        "implementer",
                        "reviewer",
                    }
                    and stage in {"initial", "correction", "review"}
                ):
                    attempts[attempt_id] = replace(
                        current,
                        provider=cast(Literal["cursor", "codex"], provider),
                        role=cast(Literal["implementer", "reviewer"], role),
                        stage=cast(Literal["initial", "correction", "review"], stage),
                        configured_model=(
                            None
                            if row["configured_model"] is None
                            else str(row["configured_model"])
                        ),
                    )
                contribution = published_contribution(row)
                if contribution is None:
                    observations.pop(attempt_id, None)
                    completeness[attempt_id] = False
                else:
                    observations[attempt_id] = [contribution]
                    completeness[attempt_id] = contribution.availability == "known"
                legacy_ids.discard(attempt_id)
                corrected = True
        if corrected:
            diagnostics.append("codex_delta_v1")
        if legacy_ids:
            if corrected:
                diagnostics.append("codex_historical_excluded")
                for legacy_id in legacy_ids:
                    observations.pop(legacy_id, None)
                    completeness[legacy_id] = False
            else:
                diagnostics.append("codex_historical_v1")
        return attempts, observations, completeness, unattributed, diagnostics

    def _collect_from_artifacts(
        self,
        conn: sqlite3.Connection,
        run_ids: tuple[str, ...],
        *,
        checkpoint: Callable[[], None] | None = None,
    ) -> tuple[
        dict[str, _Attempt],
        dict[str, list[EffectiveUsage]],
        dict[str, bool],
        int,
        list[str],
    ]:
        attempts: dict[str, _Attempt] = {}
        attempt_completeness: dict[str, bool] = {}
        unattributed_attempts = 0
        authenticated_rows: list[
            tuple[sqlite3.Row, dict[str, object], dict[str, object] | None]
        ] = []
        diagnostics: list[str] = []
        for run_id in run_ids:
            rows = _rows(conn, run_id)
            try:
                run_root = self.artifacts.run_root(run_id)
            except ValueError as exc:
                message = str(exc)
                if message in {
                    "artifact root missing",
                    "runs artifact root missing",
                    "run artifact root missing",
                }:
                    diagnostics.append("usage_evidence_not_recorded")
                else:
                    diagnostics.append("usage_evidence_integrity_error")
                unattributed_attempts += sum(
                    1 for row in rows if str(row["effect_kind"]) in _INFERENCE_EFFECTS
                )
                continue
            for row in rows:
                effect = str(row["effect_kind"])
                if (
                    effect not in _INFERENCE_EFFECTS
                    and effect != RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND
                ):
                    continue
                _checkpoint(checkpoint)
                try:
                    authenticated = authenticate_process_attempt(run_root, row, effect_kind=effect)
                    authenticated_rows.append(
                        (row, authenticated.invocation, authenticated.outcome)
                    )
                    if authenticated.outcome is not None:
                        raw_diagnostics = authenticated.outcome.get("usage_diagnostics", [])
                        if isinstance(raw_diagnostics, list):
                            diagnostics.extend(
                                item
                                for item in raw_diagnostics
                                if isinstance(item, str)
                                and 0 < len(item) <= 80
                                and item.replace("_", "").isalnum()
                            )
                    attempt = _attempt_from_authenticated(
                        row, authenticated.invocation, authenticated.outcome
                    )
                    if attempt is not None:
                        attempts[attempt.attempt_id] = attempt
                        complete = _published_contribution_complete(authenticated.outcome)
                        if complete is not None:
                            attempt_completeness[attempt.attempt_id] = complete
                except (ProcessOutputIntegrityError, ValueError):
                    diagnostics.append("attempt_usage_evidence_invalid")
                    if effect in _INFERENCE_EFFECTS:
                        unattributed_attempts += 1
        observations: dict[str, list[EffectiveUsage]] = {}
        seen: set[str] = set()
        publication_incomplete: set[str] = set()
        for row, invocation, outcome in authenticated_rows:
            if outcome is None:
                continue
            publisher_id = str(row["attempt_id"])
            publisher = attempts.get(publisher_id)
            loaded, incomplete = _load_published_observations(
                artifacts=self.artifacts,
                publisher=publisher,
                publisher_attempt_id=publisher_id,
                publisher_effect_kind=str(row["effect_kind"]),
                publisher_invocation=invocation,
                run_id=str(row["run_id"]),
                outcome=outcome,
                attempts=attempts,
                diagnostics=diagnostics,
                checkpoint=checkpoint,
            )
            publication_incomplete.update(incomplete)
            for attempt_id in incomplete:
                attempt_completeness[attempt_id] = False
            for observation in loaded:
                if observation.observation_id in seen:
                    continue
                seen.add(observation.observation_id)
                observations.setdefault(observation.scheduler_attempt_id, []).append(observation)
        for attempt in attempts.values():
            if attempt.provider != "codex":
                continue
            diagnostics.append("codex_historical_v1")
            historical, complete = _historical_codex_observations(
                artifacts=self.artifacts,
                attempt=attempt,
                diagnostics=diagnostics,
                checkpoint=checkpoint,
            )
            if complete is not None:
                attempt_completeness[attempt.attempt_id] = (
                    complete
                    and attempt_completeness.get(attempt.attempt_id) is not False
                    and attempt.attempt_id not in publication_incomplete
                )
            for observation in historical:
                if observation.observation_id in seen:
                    continue
                seen.add(observation.observation_id)
                observations.setdefault(attempt.attempt_id, []).append(observation)
        return (
            attempts,
            observations,
            attempt_completeness,
            unattributed_attempts,
            diagnostics,
        )

    def collect_direct(
        self,
        run_ids: tuple[str, ...],
        *,
        max_attempts: int,
        checkpoint: Callable[[], None] | None = None,
    ) -> DirectUsageEvidence:
        """Authenticate direct usage after bounding inference attempts.

        Artifact reads start only once the attempt count is known to fit.
        """

        if max_attempts < 0:
            raise TokenUsageScopeLimit
        unique_ids = tuple(dict.fromkeys(run_ids))
        with self.store.begin_read() as conn:
            counted = 0
            for run_id in unique_ids:
                _checkpoint(checkpoint)
                for row in _rows(conn, run_id):
                    if str(row["effect_kind"]) in _INFERENCE_EFFECTS:
                        counted += 1
                        if counted > max_attempts:
                            raise TokenUsageScopeLimit
            attempts, observations, completeness, unattributed, diagnostics = self._collect(
                conn,
                unique_ids,
                checkpoint=checkpoint,
            )
        evidence_attempts: list[DirectUsageAttempt] = []
        for attempt in attempts.values():
            items = tuple(observations.get(attempt.attempt_id, ()))
            if not items:
                state: Literal["complete", "partial", "unknown"] = "unknown"
            elif not completeness.get(
                attempt.attempt_id,
                all(item.availability == "known" for item in items),
            ):
                state = "partial"
            else:
                state = "complete"
            evidence_attempts.append(
                DirectUsageAttempt(
                    run_id=attempt.run_id,
                    attempt_id=attempt.attempt_id,
                    provider=attempt.provider,
                    role=attempt.role,
                    stage=attempt.stage,
                    configured_model=attempt.configured_model,
                    observations=items,
                    state=state,
                )
            )
        return DirectUsageEvidence(
            attempts=tuple(evidence_attempts),
            unattributed_attempts=unattributed,
            diagnostics=tuple(sorted(set(diagnostics))),
        )

    def run_report(self, run_id: str) -> RunUsageReport:
        with self.store.begin_read() as conn:
            self.store.get_run_row(conn, run_id)
            lineage_ids = self._run_ids_with_ancestors(conn, run_id)
            (
                direct_attempts,
                direct_observations,
                direct_completeness,
                direct_unattributed,
                direct_diagnostics,
            ) = self._collect(conn, (run_id,))
            (
                lineage_attempts,
                lineage_observations,
                lineage_completeness,
                lineage_unattributed,
                lineage_diagnostics,
            ) = self._collect(conn, lineage_ids)
        return RunUsageReport(
            run_id=run_id,
            direct=_aggregate_scope(
                scope="direct",
                run_ids=(run_id,),
                attempts=direct_attempts,
                observations=direct_observations,
                diagnostics=direct_diagnostics,
                attempt_completeness=direct_completeness,
                unattributed_attempts=direct_unattributed,
            ),
            recovery_lineage=_aggregate_scope(
                scope="recovery_lineage",
                run_ids=lineage_ids,
                attempts=lineage_attempts,
                observations=lineage_observations,
                diagnostics=lineage_diagnostics,
                attempt_completeness=lineage_completeness,
                unattributed_attempts=lineage_unattributed,
            ),
        )

    def sequence_report(self, sequence_id: str) -> SequenceUsageReport:
        with self.store.begin_read() as conn:
            run_ids = self._sequence_run_ids(conn, sequence_id)
            attempts, observations, completeness, unattributed, diagnostics = self._collect(
                conn, run_ids
            )
        return SequenceUsageReport(
            sequence_id=sequence_id,
            sequence=_aggregate_scope(
                scope="sequence",
                run_ids=run_ids,
                attempts=attempts,
                observations=observations,
                diagnostics=diagnostics,
                attempt_completeness=completeness,
                unattributed_attempts=unattributed,
            ),
        )


def scheduler_usage(
    run_id: str,
    *,
    db_path: Path | None = None,
    artifact_root: Path | None = None,
) -> RunUsageReport:
    return TokenUsageReadService(
        SqliteSchedulerStore.open_readonly(db_path or default_engine_db_path()),
        artifact_root=artifact_root,
    ).run_report(run_id)


def scheduler_sequence_usage(
    sequence_id: str,
    *,
    db_path: Path | None = None,
    artifact_root: Path | None = None,
) -> SequenceUsageReport:
    return TokenUsageReadService(
        SqliteSchedulerStore.open_readonly(db_path or default_engine_db_path()),
        artifact_root=artifact_root,
    ).sequence_report(sequence_id)


def render_usage_report(report: RunUsageReport | SequenceUsageReport, *, output: str) -> str:
    if output == "json":
        return report.model_dump_json(indent=2) + "\n"
    scopes = (
        (report.direct, report.recovery_lineage)
        if isinstance(report, RunUsageReport)
        else (report.sequence,)
    )
    lines = [
        f"Usage normalization: {report.normalization_version}",
    ]
    for scope in scopes:
        total = "unknown" if scope.known_total_tokens is None else str(scope.known_total_tokens)
        lines.append(
            f"{scope.scope}: known_total_tokens={total}; coverage={scope.coverage}; "
            f"attempts={scope.inference_attempts}"
        )
        if scope.diagnostics:
            lines.append("  diagnostics=" + ", ".join(scope.diagnostics))
        for item in scope.breakdowns:
            item_total = (
                "unknown" if item.known_total_tokens is None else str(item.known_total_tokens)
            )
            lines.append(
                f"  {item.provider}/{item.role}/{item.stage}: "
                f"known_total_tokens={item_total}; coverage={item.coverage}"
            )
    return "\n".join(lines) + "\n"
