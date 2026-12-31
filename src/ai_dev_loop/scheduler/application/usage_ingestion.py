"""Persist authenticated usage facts without changing operational authority."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Literal, cast

from ai_dev_loop.integration_api.process_output_auth import (
    AuthenticatedProcessAttempt,
    ProcessOutputIntegrityError,
    authenticate_process_attempt,
)
from ai_dev_loop.scheduler.application.codex_usage import (
    authenticated_key,
    freeze_stopped_rollout,
    materialize,
    stopped_rollout,
)
from ai_dev_loop.scheduler.application.contracts import (
    SchedulerEngineError,
    SchedulerEngineErrorKind,
    usage_statistics_corrupt,
)
from ai_dev_loop.scheduler.application.cursor_usage import (
    confirmed_unsent,
    direct_unsent,
    interrupted_sdk_usage,
    restore_publication,
)
from ai_dev_loop.scheduler.application.token_usage_query import (
    _INFERENCE_EFFECTS,
    _attempt_from_authenticated,
    _historical_codex_observations,
    _load_published_observations,
    _published_contribution_complete,
    _validated_fact_payload,
)
from ai_dev_loop.scheduler.domain.common import encode_utc_instant
from ai_dev_loop.scheduler.domain.cursor_contract import (
    RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND,
    RUN_CURSOR_TURN_EFFECT_KIND,
)
from ai_dev_loop.scheduler.domain.token_usage import (
    CursorEvidence,
    CursorParts,
    CursorReasoningConflict,
    ProviderNativeUsage,
    UsageObservationV1,
    confirm_cursor_usage,
    cursor_event_union,
    cursor_extends,
    cursor_reasoning_fits,
    usage_observation_id,
)
from ai_dev_loop.scheduler.domain.usage_facts import (
    USAGE_FACT_SCHEMA_VERSION,
    UsageBindingKind,
    UsageFactPayloadV1,
    UsageImportOrigin,
    UsageObservationCountersV1,
    UsageSettlement,
    UsageTerminalStatus,
    UsageWriteResult,
    canonical_json,
    canonical_sha256,
    observation_relation,
    require_relative_usage_path,
    require_sha256,
    safe_diagnostic_codes,
)
from ai_dev_loop.scheduler.infrastructure.codex_usage import remember_identity
from ai_dev_loop.scheduler.infrastructure.protected_artifacts import ProtectedArtifactStore
from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
    ReadOnlyProtectedArtifactStore,
)
from ai_dev_loop.scheduler.infrastructure.sqlite_store import (
    CODEX_USAGE_SCHEMA_VERSION,
    SqliteSchedulerStore,
)

_RECONCILE_LIMIT = 32
_TERMINAL_STATUSES = {"completed", "failed", "cancelled", "uncertain"}
_WRITE_FAILED_DIAGNOSTIC = "usage_statistics_write_failed"


class UsageIngestionBarrier(Exception):
    """Deterministic crash barrier around the usage commit boundary."""

    def __init__(self, phase: str) -> None:
        super().__init__(phase)
        self.phase = phase


def bind_usage_artifacts(
    store: SqliteSchedulerStore,
    artifacts: ProtectedArtifactStore | None,
) -> None:
    if artifacts is not None:
        store.usage_artifacts = artifacts


@dataclass(frozen=True)
class _ObservationWrite:
    counters: UsageObservationCountersV1
    logical_attempt_id: str
    run_id: str
    provider: Literal["cursor", "codex"]
    role: Literal["implementer", "reviewer"]
    stage: Literal["initial", "correction", "review"]
    native_key: str
    publisher_attempt_id: str
    source_dispatch_id: str
    source_relative_path: str
    source_digest: str
    source_format: str
    source_event_ordinal: int
    source_event_offsets: tuple[str, ...]
    import_origin: UsageImportOrigin
    completion_fence_id: str | None
    binding_kind: UsageBindingKind
    binding_sha256: str
    parts: CursorParts | None = None
    cumulative: bool = False


@dataclass(frozen=True)
class _FactWrite:
    payload: UsageFactPayloadV1
    source_paths: tuple[str, ...]
    source_digests: tuple[str, ...]
    publisher_attempt_id: str
    source_dispatch_id: str
    completion_fence_id: str | None
    binding_kind: UsageBindingKind
    binding_sha256: str
    import_origin: UsageImportOrigin
    stopped_receipt: str | None = None


def settle_ingested_attempt_usage(
    store: SqliteSchedulerStore,
    artifacts: ProtectedArtifactStore,
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    now: datetime,
    stopped_at: datetime | None = None,
) -> None:
    """Record facts or a stats-only obligation before this ingest can be settled."""

    if not store.schema_supports_usage_statistics(conn):
        return
    wrote = False
    try:
        wrote = _settle_inside(
            store,
            artifacts,
            conn,
            attempt_id=attempt_id,
            now=now,
            stopped_at=stopped_at,
        )
    except UsageIngestionBarrier:
        raise
    except sqlite3.Error:
        with suppress(Exception):
            conn.execute("SAVEPOINT usage_statistics_obligation")
            wrote = _retain_statistics_write_obligation(
                store,
                conn,
                publisher_attempt_id=attempt_id,
                now=now,
            )
            conn.execute("RELEASE SAVEPOINT usage_statistics_obligation")
    except Exception as exc:
        # Damaged accounting evidence can be repaired independently of the
        # provider. Keep first settlement retryable without reopening settled facts.
        corrupt = (
            isinstance(exc, SchedulerEngineError)
            and exc.kind == SchedulerEngineErrorKind.CORRUPTION
        )
        with suppress(Exception):
            conn.execute("SAVEPOINT usage_statistics_debt")
            logical_attempt_id = _logical_attempt_for_publisher(store, conn, attempt_id)
            wrote = _write_ledger_obligation(
                store,
                conn,
                attempt_id=logical_attempt_id or attempt_id,
                now=now,
                settlement="pending",
                diagnostic=_WRITE_FAILED_DIAGNOSTIC
                if corrupt
                else "attempt_usage_evidence_unavailable",
                publisher_attempt_id=attempt_id,
            )
            conn.execute("RELEASE SAVEPOINT usage_statistics_debt")
    if wrote and store.usage_ingestion_barrier == "before_commit":
        store.usage_ingestion_barrier = None
        raise UsageIngestionBarrier("before_commit")
    if not wrote:
        return
    if store.usage_ingestion_barrier == "before_ack":
        store.usage_ingestion_barrier = None
        return
    store.schedule_after_commit(lambda: acknowledge_settled_usage(store, now))


def _finish_stopped_usage(
    store: SqliteSchedulerStore, artifacts: ProtectedArtifactStore, attempt_id: str, now: datetime
) -> None:
    with store.begin_immediate() as conn:
        pending = store.get_usage_attempt_fact(conn, attempt_id)
        if not pending or pending["settlement_status"] != "pending":
            return
        if _WRITE_FAILED_DIAGNOSTIC in _diagnostic_codes(pending):
            attempt = store.get_attempt_by_id(conn, attempt_id)
            if attempt is not None:
                stopped_rollout(artifacts, attempt, pending)
            return
        wrote = _settle_inside(
            store, artifacts, conn, attempt_id=attempt_id, logical_attempt_id=attempt_id, now=now
        )
        if wrote and store.usage_ingestion_barrier == "before_commit":
            store.usage_ingestion_barrier = None
            raise UsageIngestionBarrier("before_commit")
    if wrote:
        acknowledge_settled_usage(store, now)


def acknowledge_settled_usage(store: SqliteSchedulerStore, now: datetime) -> None:
    with store.begin_immediate() as conn:
        store.acknowledge_classified_usage_facts(conn, now_text=encode_utc_instant(now))


def reconcile_unacknowledged_usage(
    store: SqliteSchedulerStore,
    artifacts: ProtectedArtifactStore,
    *,
    now: datetime,
) -> None:
    """Finish stats-only obligations. This does not dispatch a prompt."""

    if store.usage_artifacts is None:
        store.usage_artifacts = artifacts
    with store.begin_immediate() as conn:
        if not store.schema_supports_usage_statistics(conn):
            return
        pending = store.list_unacknowledged_usage_facts(conn, limit=_RECONCILE_LIMIT)
        for row in pending:
            if str(row["settlement_status"]) != "pending":
                continue
            logical_attempt_id = str(row["logical_attempt_id"])
            publisher_attempt_id = str(row["publisher_attempt_id"])
            try:
                _settle_inside(
                    store,
                    artifacts,
                    conn,
                    attempt_id=publisher_attempt_id,
                    now=now,
                    logical_attempt_id=logical_attempt_id,
                )
            except sqlite3.Error:
                with suppress(Exception):
                    _retain_statistics_write_obligation(
                        store,
                        conn,
                        publisher_attempt_id=publisher_attempt_id,
                        now=now,
                    )
                continue
            except Exception:
                pass
            refreshed = store.get_usage_attempt_fact(conn, logical_attempt_id)
            if refreshed is not None and str(refreshed["settlement_status"]) == "pending":
                _mark_debt_if_terminal(
                    store,
                    conn,
                    logical_attempt_id=logical_attempt_id,
                    now=now,
                )
        store.acknowledge_classified_usage_facts(conn, now_text=encode_utc_instant(now))


def merge_usage_snapshot(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    *,
    fact: _FactWrite,
    observations: tuple[_ObservationWrite, ...],
    now: datetime,
) -> UsageWriteResult:
    """Idempotent fact/observation write used by ingestion and store contracts."""

    now_text = encode_utc_instant(now)
    results: list[UsageWriteResult] = []
    kept_ids: list[str] = []
    conflict = False
    existing = store.get_usage_attempt_fact(conn, fact.payload.logical_attempt_id)
    replaced = False
    if existing is not None and fact.payload.provider == "cursor":
        prior = _validated_fact_payload(existing)
        if prior.settlement_status == "conflict":
            return "conflict"
        # An authenticated contradiction can leave no numeric observation.
        # That settled unknown is as final as a conflicting measured prefix.
        if (
            prior.settlement_status == "settled"
            and "conflicting_cursor_usage_evidence" in prior.diagnostic_codes
        ):
            return "replayed"
        invalid = "invalid_cursor_usage_evidence"
        if invalid in prior.diagnostic_codes and invalid not in fact.payload.diagnostic_codes:
            fact = replace(
                fact,
                payload=fact.payload.model_copy(
                    update={
                        "diagnostic_codes": safe_diagnostic_codes(
                            [*fact.payload.diagnostic_codes, invalid]
                        )
                    }
                ),
            )

        if prior.observation_ids and observations:

            def replay() -> UsageWriteResult:
                # Equal counters need no revision. A newly verified malformed
                # terminal still belongs to the logical fact.
                if (
                    invalid in fact.payload.diagnostic_codes
                    and invalid not in prior.diagnostic_codes
                ):
                    return _retain_diagnostic(store, conn, existing, now_text, invalid)
                return "replayed"

            if len(observations) != 1 or len(prior.observation_ids) != 1:
                raise ValueError("ambiguous SDK usage")
            stored = store.get_usage_observation(conn, prior.observation_ids[0])
            if stored is None:
                raise usage_statistics_corrupt()
            previous = UsageObservationCountersV1.model_validate_json(
                _observation_semantic_json(stored)
            )
            if canonical_sha256(previous.semantic_payload()) != stored["payload_sha256"]:
                raise usage_statistics_corrupt()
            candidate = observations[0]

            # Preserve the prefix row and select one immutable extended snapshot.
            # A stale replay can never add its prefix to the cumulative result.
            def revision_key_for(
                counters: UsageObservationCountersV1, events: CursorParts | None
            ) -> str:
                identity: list[object] = [
                    candidate.native_key,
                    counters.native.model_dump(),
                    counters.availability,
                ]
                if events:
                    identity.append(
                        {key: value.model_dump(exclude_none=True) for key, value in events.items()}
                    )
                return "sdk-total-" + canonical_sha256(identity)

            provenance = json.loads(stored["provenance_json"])
            prior_parts = {
                k: ProviderNativeUsage.model_validate(v)
                for k, v in provenance.get("cursor_events", {}).items()
            }
            revised = stored["native_key"] == revision_key_for(previous, prior_parts)
            if not revised and stored["native_key"] != candidate.native_key:
                raise ValueError("conflicting SDK identity")
            prior_cumulative = not prior_parts or provenance.get("cursor_cumulative", False)
            if prior_parts:
                offsets = json.loads(stored["source_event_offsets"])
                aggregate = cursor_event_union({}, prior_parts)[1]
                if (
                    set(prior_parts) not in (set(offsets), {canonical_sha256(o) for o in offsets})
                    or (not prior_cumulative and aggregate != previous.native)
                    or (
                        prior_cumulative
                        and (
                            not cursor_extends(aggregate, previous.native, promote=True)
                            or not cursor_reasoning_fits(prior_parts, previous.native)
                        )
                    )
                ):
                    raise usage_statistics_corrupt()
            incoming = candidate.parts or {}
            cumulative = candidate.cumulative or not incoming
            same = previous.native == candidate.counters.native
            # A read worker can be the first publisher with counters. Replaying
            # that original observation is not an extension of its own prefix.
            if (
                candidate.import_origin == "reconciliation"
                and prior.settlement_status == fact.payload.settlement_status == "settled"
                and prior.coverage == fact.payload.coverage == "partial"
                and not revised
                and previous == candidate.counters
                and prior_parts == incoming
                and prior_cumulative == cumulative
                and stored["publisher_attempt_id"] == candidate.publisher_attempt_id
                and stored["source_dispatch_id"] == candidate.source_dispatch_id
                and stored["source_digest"] == candidate.source_digest
                and stored["source_relative_path"] == candidate.source_relative_path
                and stored["binding_sha256"] == candidate.binding_sha256
            ):
                return replay()
            # A contradictory terminal may still accompany new, verified
            # event offsets. Only extend an event-only partial prefix.
            if fact.payload.settlement_status == "conflict" and (
                previous.availability != "partial"
                or prior_cumulative
                or cumulative
                or not incoming.keys() - prior_parts.keys()
            ):
                return _retain_conflict(store, conn, existing, now_text)
            if revised or previous.availability == "known":
                # Older publications can be replayed after promotion. Even then
                # an offset cannot change its counters.
                try:
                    covered = (
                        not incoming or cursor_event_union(prior_parts, incoming)[0] == prior_parts
                    )
                except ValueError:
                    return _retain_conflict(store, conn, existing, now_text)
                if (
                    (
                        candidate.counters.availability == "partial"
                        or previous.availability == "known"
                    )
                    and (
                        same
                        or cursor_extends(candidate.counters.native, previous.native, promote=True)
                    )
                    and covered
                ):
                    return replay()
            if candidate.import_origin == "reconciliation" and previous.availability == "partial":
                try:
                    if cumulative:
                        union, native, normalized = confirm_cursor_usage(
                            previous.native, candidate.counters.native, prior_parts, incoming
                        )
                    elif prior_cumulative:
                        confirm_cursor_usage(
                            candidate.counters.native, previous.native, prior_parts, incoming
                        )
                        return replay()
                    else:
                        union, native, normalized = cursor_event_union(prior_parts, incoming)
                        if union == prior_parts:
                            return replay()
                except CursorReasoningConflict as exc:
                    if prior_cumulative:
                        return _retain_conflict(store, conn, existing, now_text)
                    union, native, normalized = exc.events, exc.native, exc.normalized
                    cumulative = False
                    candidate = replace(
                        candidate,
                        counters=candidate.counters.model_copy(
                            update={"availability": "partial", "capture_complete": False}
                        ),
                    )
                    fact = replace(
                        fact,
                        payload=fact.payload.model_copy(
                            update={
                                "coverage": "partial",
                                "settlement_status": "conflict",
                                "diagnostic_codes": safe_diagnostic_codes(
                                    [
                                        *fact.payload.diagnostic_codes,
                                        "conflicting_cursor_usage_evidence",
                                    ]
                                ),
                            }
                        ),
                    )
                except ValueError:
                    return _retain_conflict(store, conn, existing, now_text)
                if not cumulative:
                    fact = replace(
                        fact,
                        source_paths=(
                            *json.loads(existing["source_paths"]),
                            *fact.source_paths,
                        ),
                        source_digests=(
                            *json.loads(existing["source_digests"]),
                            *fact.source_digests,
                        ),
                    )
                candidate = replace(
                    candidate,
                    parts=union,
                    cumulative=cumulative,
                    source_event_offsets=tuple(union),
                    counters=candidate.counters.model_copy(
                        update={"native": native, "normalized": normalized}
                    ),
                )
                revision_key = revision_key_for(candidate.counters, candidate.parts)
                identity = usage_observation_id(
                    provider="cursor",
                    role=candidate.role,
                    scheduler_attempt_id=candidate.logical_attempt_id,
                    native_key=revision_key,
                )
                observations = (
                    replace(
                        candidate,
                        native_key=revision_key,
                        counters=candidate.counters.model_copy(update={"observation_id": identity}),
                    ),
                )
                replaced = True
            elif revised:
                if same:
                    return replay()
                raise ValueError("conflicting SDK result")
    for observation in observations:
        result = _merge_observation(store, conn, observation, now_text=now_text)
        results.append(result)
        if result == "conflict":
            conflict = True
        else:
            kept_ids.append(observation.counters.observation_id)
    if existing is not None and not replaced:
        for item in json.loads(str(existing["fact_payload"])).get("observation_ids", []):
            if isinstance(item, str) and item not in kept_ids:
                kept_ids.append(item)
    payload = fact.payload.model_copy(update={"observation_ids": tuple(sorted(set(kept_ids)))})
    if conflict:
        codes = tuple(dict.fromkeys((*payload.diagnostic_codes, "usage_payload_conflict")))
        retained = _stored_coverage(None if existing is None else existing["coverage"])
        payload = payload.model_copy(
            update={
                "diagnostic_codes": codes,
                "settlement_status": "conflict",
                "coverage": retained,
            }
        )
    result = _merge_fact(store, conn, fact, payload, now_text=now_text)
    results.append(result)
    if "conflict" in results:
        return "conflict"
    if "enriched" in results:
        return "enriched"
    if "inserted" in results:
        return "inserted"
    return "replayed"


@contextmanager
def _statistics_savepoint(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("SAVEPOINT usage_statistics")
    try:
        yield
        conn.execute("RELEASE SAVEPOINT usage_statistics")
    except Exception:
        _rollback_savepoint(conn, "usage_statistics")
        raise


def _settle_inside(
    store: SqliteSchedulerStore,
    artifacts: ProtectedArtifactStore,
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    now: datetime,
    logical_attempt_id: str | None = None,
    stopped_at: datetime | None = None,
) -> bool:
    attempt = store.get_attempt_by_id(conn, attempt_id)
    if attempt is None:
        return False
    effect = store.get_effect_by_dispatch_id(conn, str(attempt["dispatch_id"]))
    if effect is None:
        return False
    effect_kind = str(effect["effect_kind"])
    if (
        effect_kind not in _INFERENCE_EFFECTS
        and effect_kind != RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND
    ):
        return False
    status = str(attempt["status"])
    if status not in _TERMINAL_STATUSES:
        return False
    interrupted = (
        attempt["component"] in ("codex", "codex_implementer")
        and status in ("uncertain", "cancelled")
        and not attempt["completion_envelope_sha256"]
        and store._user_version(conn) >= CODEX_USAGE_SCHEMA_VERSION
    )
    if interrupted:
        previous = store.get_usage_attempt_fact(conn, attempt_id)
        if previous is None and stopped_at is None:
            # Cancellation can precede the first authoritative stop observation.
            return False
        if previous and (
            logical_attempt_id is None
            or _validated_fact_payload(previous).settlement_status != "pending"
        ):
            return False
    readonly = ReadOnlyProtectedArtifactStore(artifacts.artifact_root)
    try:
        run_root = readonly.run_root(str(attempt["run_id"]))
        authenticated = authenticate_process_attempt(run_root, attempt, effect_kind=effect_kind)
    except (ProcessOutputIntegrityError, ValueError, OSError, TypeError, KeyError):
        authenticated = None
    if (
        authenticated
        and authenticated.outcome
        and attempt["component"] in ("codex", "codex_implementer")
        and attempt["completion_fence_id"]
        and attempt["completion_envelope_sha256"]
        and store._user_version(conn) >= CODEX_USAGE_SCHEMA_VERSION
    ):
        key = authenticated_key(
            authenticated.invocation,
            authenticated.outcome,
            reviewer=attempt["component"] == "codex",
        )
        if key:
            # Retain negative evidence in the scheduler transaction even if the
            # subsequent counter savepoint rolls back to a pending obligation.
            with _statistics_savepoint(conn):
                remember_identity(conn, attempt_id, key)
    frozen = None
    if interrupted and authenticated is not None and not authenticated.outcome:
        if previous is None and stopped_at is not None:
            receipt = freeze_stopped_rollout(
                attempt, authenticated.invocation, stopped_at, conn=conn
            )
            # Publish only after the authenticated cutoff has committed. All
            # stopped-worker callers share this boundary, including abort.
            store.schedule_after_commit(
                lambda: _finish_stopped_usage(store, artifacts, attempt_id, now)
            )
            try:
                _write_classified_without_counters(
                    store,
                    conn,
                    attempt=attempt,
                    publisher_attempt_id=attempt_id,
                    now=now,
                    coverage=None,
                    settlement="pending",
                    diagnostic="codex_stopped_pending",
                    import_origin="ingestion",
                    configured_model=None,
                    receipt=receipt,
                )
            except sqlite3.Error:
                # A pre-INSERT failure leaves no row to reopen. Pass the same
                # frozen bytes to the fallback, including an empty capture.
                _retain_statistics_write_obligation(
                    store, conn, publisher_attempt_id=attempt_id, now=now, receipt=receipt
                )
            return False
        if previous is not None:
            frozen = stopped_rollout(artifacts, attempt, previous)
    with _statistics_savepoint(conn):
        if authenticated is None:
            return _write_ledger_obligation(
                store,
                conn,
                attempt_id=logical_attempt_id or attempt_id,
                now=now,
                settlement="pending",
                diagnostic="attempt_usage_evidence_unavailable",
            )
        return _settle_authenticated(
            store,
            readonly,
            conn,
            attempt=attempt,
            effect=effect,
            authenticated=authenticated,
            frozen=frozen,
            logical_attempt_id=logical_attempt_id,
            now=now,
        )


def _merge_interrupted_checkpoint(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    logical: sqlite3.Row,
    checkpoint: tuple[UsageObservationV1, CursorEvidence],
    configured_model: str | None,
    now: datetime,
) -> None:
    """Install the journal prefix before a read worker can confirm or contradict it."""
    item, parts = checkpoint
    if (
        item.scheduler_attempt_id != logical["attempt_id"]
        or item.run_id != logical["run_id"]
        or item.source_dispatch_id != logical["dispatch_id"]
    ):
        raise ValueError("unbound Cursor checkpoint")
    previous = store.get_usage_attempt_fact(conn, item.scheduler_attempt_id)
    if previous and _validated_fact_payload(previous).observation_ids:
        return
    kind, digest = _binding(logical)
    fence = _fence(logical)
    origin: UsageImportOrigin = (
        "ingestion" if item.publisher_attempt_id == item.scheduler_attempt_id else "reconciliation"
    )
    write = _observation_write(
        item,
        parts=parts,
        publisher_attempt_id=item.publisher_attempt_id,
        import_origin=origin,
        completion_fence_id=fence,
        binding_kind=kind,
        binding_sha256=digest,
    )
    payload = UsageFactPayloadV1(
        logical_attempt_id=item.scheduler_attempt_id,
        run_id=item.run_id,
        provider="cursor",
        role=item.role,
        stage=item.stage,
        configured_model=configured_model,
        terminal_status=_terminal_status(str(logical["status"])),
        coverage="complete" if item.capture_complete else "partial",
        settlement_status="conflict" if parts.conflict else "settled",
        diagnostic_codes=(
            "cursor_usage_journal_recovered",
            *(("conflicting_cursor_usage_evidence",) if parts.conflict else ()),
            *(("invalid_cursor_usage_evidence",) if parts.invalid else ()),
        ),
        import_origin=origin,
    )
    merge_usage_snapshot(
        store,
        conn,
        fact=_FactWrite(
            payload=payload,
            source_paths=(write.source_relative_path,),
            source_digests=(write.source_digest,),
            publisher_attempt_id=item.publisher_attempt_id,
            source_dispatch_id=item.source_dispatch_id,
            completion_fence_id=fence,
            binding_kind=kind,
            binding_sha256=digest,
            import_origin=origin,
        ),
        observations=(write,),
        now=now,
    )


def _settle_authenticated(
    store: SqliteSchedulerStore,
    readonly: ReadOnlyProtectedArtifactStore,
    conn: sqlite3.Connection,
    *,
    attempt: sqlite3.Row,
    effect: sqlite3.Row,
    authenticated: AuthenticatedProcessAttempt,
    frozen: dict[str, object] | None,
    logical_attempt_id: str | None,
    now: datetime,
) -> bool:
    attempt_id = str(attempt["attempt_id"])
    effect_kind = str(effect["effect_kind"])
    invocation = authenticated.invocation
    outcome = authenticated.outcome
    source_attempt_id = logical_attempt_id or _logical_attempt_id(
        effect_kind, attempt_id, invocation
    )
    logical = (
        attempt
        if source_attempt_id == attempt_id
        else store.get_attempt_by_id(conn, source_attempt_id)
    )
    if logical is None:
        return False
    logical_effect = (
        effect
        if source_attempt_id == attempt_id
        else store.get_effect_by_dispatch_id(conn, str(logical["dispatch_id"]))
    )
    if logical_effect is None or str(logical_effect["effect_kind"]) not in _INFERENCE_EFFECTS:
        return False
    if (
        effect_kind == RUN_CURSOR_TURN_EFFECT_KIND
        and outcome is not None
        and direct_unsent(readonly, invocation, outcome)
    ):
        return _write_classified_without_counters(
            store,
            conn,
            attempt=logical,
            publisher_attempt_id=attempt_id,
            now=now,
            coverage="not_applicable",
            settlement="settled",
            diagnostic=None,
            import_origin="ingestion",
            configured_model=None,
        )
    try:
        logical_root = readonly.run_root(str(logical["run_id"]))
        logical_auth = (
            authenticated
            if source_attempt_id == attempt_id
            else authenticate_process_attempt(
                logical_root,
                logical,
                effect_kind=str(logical_effect["effect_kind"]),
            )
        )
    except (ProcessOutputIntegrityError, ValueError, OSError, TypeError, KeyError):
        return _write_ledger_obligation(
            store,
            conn,
            attempt_id=source_attempt_id,
            now=now,
            settlement="pending",
            diagnostic="attempt_usage_evidence_unavailable",
        )
    projected = _attempt_from_authenticated(
        logical,
        logical_auth.invocation,
        logical_auth.outcome,
        effect_kind=str(logical_effect["effect_kind"]),
    )
    if projected is None:
        return False
    if effect_kind == RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND and confirmed_unsent(
        readonly, invocation, outcome or {}, source_attempt_id, str(logical["dispatch_id"])
    ):
        return _write_classified_without_counters(
            store,
            conn,
            attempt=logical,
            publisher_attempt_id=attempt_id,
            now=now,
            coverage="not_applicable",
            settlement="settled",
            diagnostic=None,
            import_origin="reconciliation",
            configured_model=projected.configured_model,
        )
    diagnostics: list[str] = []
    if (
        effect_kind == RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND
        and outcome
        and "usage_observations" not in outcome
    ):
        try:
            outcome = restore_publication(
                readonly,
                invocation,
                outcome,
                source=source_attempt_id,
                dispatch=str(logical["dispatch_id"]),
                run=str(logical["run_id"]),
            )
        except Exception:
            diagnostics.append("cursor_usage_checkpoint_invalid")
    diagnostics.extend(safe_diagnostic_codes((outcome or {}).get("usage_diagnostics", [])))
    parts = CursorEvidence()
    observations, incomplete = _load_published_observations(
        event_parts=parts,
        artifacts=readonly,
        publisher=projected if effect_kind in _INFERENCE_EFFECTS else None,
        publisher_attempt_id=attempt_id,
        publisher_effect_kind=effect_kind,
        publisher_invocation=invocation,
        run_id=str(logical["run_id"]),
        outcome=outcome or {},
        attempts={projected.attempt_id: projected},
        diagnostics=diagnostics,
    )
    recovered = None
    if projected.provider == "cursor":
        # A cancelled source can lack a completion envelope. Its authenticated
        # reconciliation intent still pins the journal, independently of any
        # terminal usage published by that same read worker.
        if source_attempt_id != attempt_id and not logical_auth.outcome:
            prefix_parts = CursorEvidence()
            try:
                prefix = interrupted_sdk_usage(
                    readonly,
                    invocation,
                    outcome or {},
                    publisher=attempt_id,
                    source=projected.attempt_id,
                    dispatch=projected.dispatch_id,
                    run_id=projected.run_id,
                    event_parts=prefix_parts,
                )
            except Exception:
                diagnostics.append("cursor_usage_checkpoint_invalid")
            else:
                if prefix_parts.invalid:
                    diagnostics.append("invalid_cursor_usage_evidence")
                if prefix_parts.conflict and not prefix:
                    # Contradictory offsets can leave no usable counters. The
                    # journal still disqualifies a later native confirmation.
                    existing = store.get_usage_attempt_fact(conn, source_attempt_id)
                    if existing and _validated_fact_payload(existing).observation_ids:
                        _retain_conflict(store, conn, existing, encode_utc_instant(now))
                        return True
                    return _write_classified_without_counters(
                        store,
                        conn,
                        attempt=logical,
                        publisher_attempt_id=source_attempt_id,
                        now=now,
                        coverage="unknown",
                        settlement="settled",
                        diagnostic="conflicting_cursor_usage_evidence",
                        import_origin="ingestion",
                        configured_model=projected.configured_model,
                        extra_diagnostics=("invalid_cursor_usage_evidence",)
                        if prefix_parts.invalid
                        else (),
                    )
                if prefix:
                    _merge_interrupted_checkpoint(
                        store,
                        conn,
                        logical,
                        (prefix, prefix_parts),
                        projected.configured_model,
                        now,
                    )
        elif (
            not observations
            and not incomplete
            and (outcome or {}).get("failure_kind")
            in ("cursor_sdk_worker_lost", "cursor_sdk_native_run_uncertain")
        ):
            try:
                recovered = interrupted_sdk_usage(
                    readonly,
                    invocation,
                    outcome or {},
                    publisher=attempt_id,
                    source=projected.attempt_id,
                    dispatch=projected.dispatch_id,
                    run_id=projected.run_id,
                    event_parts=parts,
                )
                if recovered:
                    observations.append(recovered)
                    diagnostics.append("cursor_usage_journal_recovered")
            except Exception:
                diagnostics.append("cursor_usage_checkpoint_invalid")
    if parts.invalid:
        diagnostics.append("invalid_cursor_usage_evidence")
    if parts.conflict:
        diagnostics.append("conflicting_cursor_usage_evidence")
    if (
        attempt_id != source_attempt_id
        and "conflicting_cursor_usage_evidence" in diagnostics
        and not parts.events
    ):
        existing = store.get_usage_attempt_fact(conn, source_attempt_id)
        if existing:
            prior = _validated_fact_payload(existing)
            if prior.observation_ids:
                _retain_conflict(store, conn, existing, encode_utc_instant(now))
                return True
            if prior.settlement_status == "settled" and prior.coverage == "unknown":
                _retain_diagnostic(
                    store,
                    conn,
                    existing,
                    encode_utc_instant(now),
                    "conflicting_cursor_usage_evidence",
                )
                return True
    if not observations and (attempt_id != source_attempt_id or projected.provider == "cursor"):
        # A read worker with no additional evidence cannot downgrade the
        # source or replace an outstanding obligation to ingest another result.
        existing = store.get_usage_attempt_fact(conn, source_attempt_id)
        if existing is not None and _validated_fact_payload(existing).observation_ids:
            if attempt_id != source_attempt_id and "invalid_cursor_usage_evidence" in diagnostics:
                _retain_diagnostic(
                    store, conn, existing, encode_utc_instant(now), "invalid_cursor_usage_evidence"
                )
                return True
            if attempt_id != source_attempt_id or not outcome:
                return False
            if (
                existing["publisher_attempt_id"] != source_attempt_id
                and not incomplete
                and outcome.get("usage_observations", []) == []
                and "conflicting_cursor_usage_evidence" not in diagnostics
            ):
                return False
    raw_bindings = (outcome or {}).get("usage_observations", [])
    bound_count = (
        sum(1 for item in raw_bindings if isinstance(item, dict))
        if isinstance(raw_bindings, list)
        else 0
    )
    binding_gap = bool(incomplete) or bound_count > len(observations)
    if projected.provider == "codex" and (not observations or binding_gap):
        historical, historical_complete = _historical_codex_observations(
            artifacts=readonly,
            attempt=projected,
            diagnostics=diagnostics,
        )
    else:
        historical, historical_complete = [], None
    seen = {item.observation_id for item in observations}
    for item in historical:
        if item.observation_id not in seen:
            observations.append(item)
            seen.add(item.observation_id)
    recovered_gap = False
    published_gap_closed = (
        binding_gap
        and bound_count > 0
        and len(historical) >= bound_count
        and {item.observation_id for item in historical} <= seen
    )
    if published_gap_closed:
        binding_gap = False
        recovered_gap = True
        incomplete = set()
        diagnostics = [code for code in diagnostics if code != "usage_observation_integrity_error"]
    if binding_gap and not observations:
        return _write_classified_without_counters(
            store,
            conn,
            attempt=logical,
            publisher_attempt_id=attempt_id,
            now=now,
            coverage=None,
            settlement="debt",
            diagnostic="usage_source_debt",
            import_origin=_origin(effect_kind),
            configured_model=projected.configured_model,
            extra_diagnostics=tuple(diagnostics),
        )
    binding_kind, binding_sha = _binding(logical)
    fence = _fence(logical)
    origin = _origin(effect_kind)
    writes: list[_ObservationWrite] = []
    for item in observations:
        try:
            writes.append(
                _observation_write(
                    item,
                    parts=parts,
                    publisher_attempt_id=attempt_id,
                    import_origin=origin,
                    completion_fence_id=fence,
                    binding_kind=binding_kind,
                    binding_sha256=binding_sha,
                )
            )
        except ValueError:
            diagnostics.append("usage_observation_integrity_error")
    if binding_gap and not writes:
        return _write_classified_without_counters(
            store,
            conn,
            attempt=logical,
            publisher_attempt_id=attempt_id,
            now=now,
            coverage=None,
            settlement="debt",
            diagnostic="usage_source_debt",
            import_origin=origin,
            configured_model=projected.configured_model,
            extra_diagnostics=tuple(diagnostics),
        )
    if binding_gap:
        coverage = None
        settlement_status: UsageSettlement = "debt"
        diagnostics.append("usage_source_debt")
    else:
        contribution_complete = _published_contribution_complete(outcome)
        if recovered is not None:
            contribution_complete = recovered.capture_complete
        elif recovered_gap and historical_complete:
            contribution_complete = True
        elif contribution_complete is None:
            contribution_complete = historical_complete
        coverage = _coverage(
            observations=writes,
            contribution_complete=bool(contribution_complete) and not incomplete,
            incomplete=bool(incomplete),
        )
        settlement_status = (
            "conflict"
            if writes and "conflicting_cursor_usage_evidence" in diagnostics
            else "settled"
        )
    payload = UsageFactPayloadV1(
        logical_attempt_id=str(logical["attempt_id"]),
        run_id=str(logical["run_id"]),
        provider=projected.provider,
        role=projected.role,
        stage=projected.stage,
        configured_model=projected.configured_model,
        terminal_status=_terminal_status(str(logical["status"])),
        coverage=coverage,
        settlement_status=settlement_status,
        diagnostic_codes=tuple(dict.fromkeys(safe_diagnostic_codes(diagnostics))),
        import_origin=origin,
    )
    paths = tuple(item.source_relative_path for item in writes)
    digests = tuple(item.source_digest for item in writes)
    if frozen:
        pending = store.get_usage_attempt_fact(conn, source_attempt_id)
        if pending is None:
            raise usage_statistics_corrupt()
        original = _validated_fact_payload(pending)
        # A later abort may fence an already stopped uncertain worker. The
        # receipt, ledger binding and boundary all describe the original stop.
        fence = pending["completion_fence_id"]
        binding_kind, binding_sha = _ledger_binding(
            source_attempt_id, original.terminal_status, fence
        )
        if (
            original.run_id != payload.run_id
            or original.logical_attempt_id != source_attempt_id
            or pending["source_dispatch_id"] != logical["dispatch_id"]
            or pending["binding_kind"] != binding_kind
            or pending["binding_sha256"] != binding_sha
            or (
                (original.terminal_status, fence) != (payload.terminal_status, _fence(logical))
                and not (
                    original.terminal_status == "uncertain"
                    and fence is None
                    and payload.terminal_status == "cancelled"
                )
            )
        ):
            raise usage_statistics_corrupt()
        payload = payload.model_copy(update={"terminal_status": original.terminal_status})
        paths = tuple(json.loads(pending["source_paths"]))
        digests = tuple(json.loads(pending["source_digests"]))
    merge_usage_snapshot(
        store,
        conn,
        fact=_FactWrite(
            payload=payload,
            source_paths=paths,
            source_digests=digests,
            publisher_attempt_id=attempt_id,
            source_dispatch_id=str(logical["dispatch_id"]),
            completion_fence_id=fence,
            binding_kind=binding_kind,
            binding_sha256=binding_sha,
            import_origin=origin,
        ),
        observations=tuple(writes),
        now=now,
    )
    if projected.provider == "codex" and store._user_version(conn) >= CODEX_USAGE_SCHEMA_VERSION:
        materialize(
            conn,
            attempt=logical,
            invocation=invocation,
            outcome=outcome or {},
            observations=tuple(observations),
            frozen=frozen,
        )
    return True


def _write_ledger_obligation(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    *,
    attempt_id: str,
    now: datetime,
    settlement: UsageSettlement,
    diagnostic: str,
    publisher_attempt_id: str | None = None,
) -> bool:
    attempt = store.get_attempt_by_id(conn, attempt_id)
    if attempt is None:
        return False
    effect = store.get_effect_by_dispatch_id(conn, str(attempt["dispatch_id"]))
    if effect is None or str(effect["effect_kind"]) not in _INFERENCE_EFFECTS:
        return False
    existing = store.get_usage_attempt_fact(conn, attempt_id)
    if existing is not None and str(existing["settlement_status"]) in {
        "settled",
        "conflict",
        "debt",
    }:
        return False
    return _write_classified_without_counters(
        store,
        conn,
        attempt=attempt,
        publisher_attempt_id=publisher_attempt_id or attempt_id,
        now=now,
        coverage=None,
        settlement=settlement,
        diagnostic=diagnostic,
        import_origin="ingestion",
        configured_model=None
        if existing is None or existing["configured_model"] is None
        else str(existing["configured_model"]),
    )


def _retain_statistics_write_obligation(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    *,
    publisher_attempt_id: str,
    now: datetime,
    receipt: tuple[str, str, str] | None = None,
) -> bool:
    logical_attempt_id = _logical_attempt_for_publisher(store, conn, publisher_attempt_id)
    if logical_attempt_id is None:
        return False
    attempt = store.get_attempt_by_id(conn, logical_attempt_id)
    if attempt is None:
        return False
    publisher = store.get_attempt_by_id(conn, publisher_attempt_id)
    if publisher is None:
        return False
    publisher_effect = store.get_effect_by_dispatch_id(conn, str(publisher["dispatch_id"]))
    origin: UsageImportOrigin = (
        "reconciliation"
        if publisher_effect is not None
        and str(publisher_effect["effect_kind"]) == RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND
        else "ingestion"
    )
    existing = store.get_usage_attempt_fact(conn, logical_attempt_id)
    if existing is None:
        return _write_classified_without_counters(
            store,
            conn,
            attempt=attempt,
            publisher_attempt_id=publisher_attempt_id,
            now=now,
            coverage=None,
            settlement="pending",
            diagnostic=_WRITE_FAILED_DIAGNOSTIC,
            import_origin=origin,
            configured_model=None,
            receipt=receipt,
        )
    payload = UsageFactPayloadV1.model_validate_json(str(existing["fact_payload"]))
    payload = payload.model_copy(
        update={
            "coverage": None,
            "settlement_status": "pending",
            "import_origin": origin,
            "diagnostic_codes": tuple(
                dict.fromkeys((*payload.diagnostic_codes, _WRITE_FAILED_DIAGNOSTIC))
            ),
        }
    )
    body = payload.model_dump(mode="json")
    try:
        provenance = json.loads(str(existing["provenance_json"]))
    except json.JSONDecodeError:
        provenance = {}
    if not isinstance(provenance, dict):
        provenance = {}
    provenance["publisher_attempt_id"] = publisher_attempt_id
    provenance["import_origin"] = origin
    store.reopen_usage_statistics_obligation(
        conn,
        logical_attempt_id=logical_attempt_id,
        publisher_attempt_id=publisher_attempt_id,
        fact_payload=canonical_json(body),
        payload_sha256=canonical_sha256(body),
        diagnostic_codes=canonical_json(list(payload.diagnostic_codes)),
        import_origin=origin,
        provenance_json=canonical_json(provenance),
        now_text=encode_utc_instant(now),
    )
    return True


def _logical_attempt_for_publisher(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    publisher_attempt_id: str,
) -> str | None:
    attempt = store.get_attempt_by_id(conn, publisher_attempt_id)
    if attempt is None:
        return None
    effect = store.get_effect_by_dispatch_id(conn, str(attempt["dispatch_id"]))
    if effect is None:
        return None
    effect_kind = str(effect["effect_kind"])
    if effect_kind in _INFERENCE_EFFECTS:
        return publisher_attempt_id
    if effect_kind != RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND:
        return None
    try:
        payload = json.loads(str(effect["effect_payload"]))
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    recovery_key = payload.get("recovery_key")
    if not isinstance(recovery_key, str) or not recovery_key:
        return None
    row = store.get_cursor_sdk_reconciliation_by_key(conn, recovery_key=recovery_key)
    if row is None:
        return None
    source_attempt_id = row["source_attempt_id"]
    if not isinstance(source_attempt_id, str) or not source_attempt_id:
        return None
    return source_attempt_id


def _diagnostic_codes(row: sqlite3.Row) -> tuple[str, ...]:
    try:
        value = json.loads(str(row["diagnostic_codes"]))
    except json.JSONDecodeError:
        return ()
    if not isinstance(value, list):
        return ()
    return tuple(item for item in value if isinstance(item, str))


def _mark_debt_if_terminal(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    *,
    logical_attempt_id: str,
    now: datetime,
) -> None:
    attempt = store.get_attempt_by_id(conn, logical_attempt_id)
    if attempt is None or str(attempt["status"]) not in {"completed", "failed", "cancelled"}:
        return
    existing = store.get_usage_attempt_fact(conn, logical_attempt_id)
    if existing is None or str(existing["settlement_status"]) != "pending":
        return
    if _WRITE_FAILED_DIAGNOSTIC in _diagnostic_codes(existing):
        return
    _write_classified_without_counters(
        store,
        conn,
        attempt=attempt,
        publisher_attempt_id=str(existing["publisher_attempt_id"]),
        now=now,
        coverage=None,
        settlement="debt",
        diagnostic="usage_source_debt",
        import_origin=cast(UsageImportOrigin, str(existing["import_origin"])),
        configured_model=None
        if existing["configured_model"] is None
        else str(existing["configured_model"]),
    )


def _write_classified_without_counters(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    *,
    attempt: sqlite3.Row,
    publisher_attempt_id: str,
    now: datetime,
    coverage: Literal["complete", "partial", "unknown", "not_applicable"] | None,
    settlement: UsageSettlement,
    diagnostic: str | None,
    import_origin: UsageImportOrigin,
    configured_model: str | None,
    extra_diagnostics: tuple[str, ...] = (),
    receipt: tuple[str, str, str] | None = None,
) -> bool:
    if str(attempt["status"]) not in _TERMINAL_STATUSES:
        return False
    effect = store.get_effect_by_dispatch_id(conn, str(attempt["dispatch_id"]))
    if effect is None:
        return False
    binding_kind, binding_sha = _binding(attempt)
    codes = tuple(dict.fromkeys(code for code in (*extra_diagnostics, diagnostic) if code))
    payload = UsageFactPayloadV1(
        logical_attempt_id=str(attempt["attempt_id"]),
        run_id=str(attempt["run_id"]),
        provider=_provider_for_effect(str(effect["effect_kind"])),
        role=_role_for_effect(str(effect["effect_kind"])),
        stage=_stage_for_effect(effect),
        configured_model=configured_model,
        terminal_status=_terminal_status(str(attempt["status"])),
        coverage=coverage,
        settlement_status=settlement,
        diagnostic_codes=safe_diagnostic_codes(list(codes)),
        import_origin=import_origin,
    )
    merge_usage_snapshot(
        store,
        conn,
        fact=_FactWrite(
            payload=payload,
            stopped_receipt=receipt[2] if receipt else None,
            source_paths=(receipt[0],) if receipt else (),
            source_digests=(receipt[1],) if receipt else (),
            publisher_attempt_id=publisher_attempt_id,
            source_dispatch_id=str(attempt["dispatch_id"]),
            completion_fence_id=_fence(attempt),
            binding_kind=binding_kind,
            binding_sha256=binding_sha,
            import_origin=import_origin,
        ),
        observations=(),
        now=now,
    )
    return True


def _merge_observation(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    observation: _ObservationWrite,
    *,
    now_text: str,
) -> UsageWriteResult:
    existing = store.get_usage_observation(conn, observation.counters.observation_id)
    if existing is None:
        store.insert_usage_observation(conn, _observation_values(observation, now_text=now_text))
        return "inserted"
    if observation.provider == "codex" and (
        existing["source_digest"] != observation.source_digest
        or existing["source_dispatch_id"] != observation.source_dispatch_id
        or existing["source_event_ordinal"] != observation.source_event_ordinal
        or existing["completion_fence_id"] != observation.completion_fence_id
        or existing["binding_sha256"] != observation.binding_sha256
    ):
        return "conflict"
    try:
        current = UsageObservationCountersV1.model_validate_json(
            _observation_semantic_json(existing)
        )
    except (ValueError, TypeError) as exc:
        raise usage_statistics_corrupt() from exc
    relation = observation_relation(current, observation.counters)
    if relation == "replayed":
        return "replayed"
    if relation == "conflict":
        return "conflict"
    store.update_usage_observation(
        conn,
        observation_id=observation.counters.observation_id,
        values={
            "capture_complete": 1 if observation.counters.capture_complete else 0,
            "availability": observation.counters.availability,
            "native_payload": observation.counters.native.model_dump_json(),
            "normalized_payload": observation.counters.normalized.model_dump_json(),
            "payload_sha256": canonical_sha256(observation.counters.semantic_payload()),
            "source_event_offsets": canonical_json(list(observation.source_event_offsets)),
            "verified_at": now_text,
            "updated_at": now_text,
        },
    )
    return "enriched"


def _retain_conflict(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    existing: sqlite3.Row,
    now_text: str,
    diagnostic: str = "conflicting_cursor_usage_evidence",
) -> UsageWriteResult:
    return _retain_diagnostic(store, conn, existing, now_text, diagnostic, conflict=True)


def _retain_diagnostic(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    existing: sqlite3.Row,
    now_text: str,
    diagnostic: str,
    *,
    conflict: bool = False,
) -> UsageWriteResult:
    prior = _validated_fact_payload(existing)
    if prior.settlement_status == "conflict":
        return "conflict"
    if conflict or diagnostic not in prior.diagnostic_codes:
        payload = prior.model_copy(
            update={
                "settlement_status": "conflict" if conflict else prior.settlement_status,
                "diagnostic_codes": safe_diagnostic_codes([*prior.diagnostic_codes, diagnostic]),
            }
        )
        store.update_usage_attempt_fact(
            conn,
            logical_attempt_id=prior.logical_attempt_id,
            values={
                **{
                    name: existing[name]
                    for name in (
                        "publisher_attempt_id",
                        "import_origin",
                        "provenance_json",
                        "configured_model",
                        "coverage",
                        "source_paths",
                        "source_digests",
                        "verified_at",
                    )
                },
                "settlement_status": "conflict" if conflict else prior.settlement_status,
                "diagnostic_codes": canonical_json(list(payload.diagnostic_codes)),
                "fact_payload": canonical_json(payload.model_dump(mode="json")),
                "payload_sha256": canonical_sha256(payload.model_dump(mode="json")),
                "acknowledgement": "pending",
                "updated_at": now_text,
            },
        )
        return "conflict" if conflict else "enriched"
    return "replayed"


def _merge_fact(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    fact: _FactWrite,
    payload: UsageFactPayloadV1,
    *,
    now_text: str,
) -> UsageWriteResult:
    body = payload.model_dump(mode="json")
    text = canonical_json(body)
    digest = canonical_sha256(body)
    existing = store.get_usage_attempt_fact(conn, payload.logical_attempt_id)
    if existing is None:
        provenance = _provenance(fact, now_text=now_text)
        store.insert_usage_attempt_fact(
            conn,
            {
                "logical_attempt_id": payload.logical_attempt_id,
                "run_id": payload.run_id,
                "provider": payload.provider,
                "role": payload.role,
                "stage": payload.stage,
                "configured_model": payload.configured_model,
                "terminal_status": payload.terminal_status,
                "coverage": payload.coverage,
                "settlement_status": payload.settlement_status,
                "diagnostic_codes": canonical_json(list(payload.diagnostic_codes)),
                "fact_payload": text,
                "payload_sha256": digest,
                "schema_version": USAGE_FACT_SCHEMA_VERSION,
                "normalization_version": payload.normalization_version,
                "import_origin": fact.import_origin,
                "source_paths": canonical_json(list(fact.source_paths)),
                "source_digests": canonical_json(list(fact.source_digests)),
                "publisher_attempt_id": fact.publisher_attempt_id,
                "source_dispatch_id": fact.source_dispatch_id,
                "completion_fence_id": fact.completion_fence_id,
                "binding_kind": fact.binding_kind,
                "binding_sha256": fact.binding_sha256,
                "acknowledgement": "pending",
                "provenance_json": provenance,
                "verified_at": None if payload.settlement_status == "pending" else now_text,
                "created_at": now_text,
                "updated_at": now_text,
            },
        )
        return "inserted"
    _validated_fact_payload(existing)
    if str(existing["payload_sha256"]) == digest and str(existing["fact_payload"]) == text:
        return "replayed"
    if not _fact_enrichment_allowed(existing, payload):
        return _retain_conflict(store, conn, existing, now_text, "usage_payload_conflict")
    stored_model = existing["configured_model"]
    store.update_usage_attempt_fact(
        conn,
        logical_attempt_id=payload.logical_attempt_id,
        values={
            "publisher_attempt_id": fact.publisher_attempt_id,
            "import_origin": payload.import_origin,
            "provenance_json": _provenance(fact, now_text=now_text),
            "configured_model": payload.configured_model
            if payload.configured_model is not None
            else stored_model,
            "coverage": payload.coverage,
            "settlement_status": payload.settlement_status,
            "diagnostic_codes": canonical_json(list(payload.diagnostic_codes)),
            "fact_payload": text,
            "payload_sha256": digest,
            "source_paths": canonical_json(list(fact.source_paths))
            if fact.source_paths
            else str(existing["source_paths"]),
            "source_digests": canonical_json(list(fact.source_digests))
            if fact.source_digests
            else str(existing["source_digests"]),
            "acknowledgement": "pending",
            "verified_at": None if payload.settlement_status == "pending" else now_text,
            "updated_at": now_text,
        },
    )
    return "enriched"


def _fact_enrichment_allowed(existing: sqlite3.Row, candidate: UsageFactPayloadV1) -> bool:
    if str(existing["run_id"]) != candidate.run_id:
        return False
    if str(existing["provider"]) != candidate.provider or str(existing["role"]) != candidate.role:
        return False
    if str(existing["stage"]) != candidate.stage:
        return False
    existing_model = existing["configured_model"]
    if existing_model is not None and candidate.configured_model not in {None, str(existing_model)}:
        return False
    previous = str(existing["settlement_status"])
    if previous == "conflict":
        return False
    if previous in {"settled", "debt"} and candidate.settlement_status == "pending":
        return False
    if previous == "debt" and candidate.settlement_status != "debt":
        return candidate.coverage in {"partial", "complete"} and bool(candidate.observation_ids)
    previous_coverage = existing["coverage"]
    if previous_coverage is None:
        return True
    if candidate.coverage is None:
        return False
    ranks = {"unknown": 0, "not_applicable": 0, "partial": 1, "complete": 2}
    return ranks[candidate.coverage] >= ranks[str(previous_coverage)]


def _observation_values(observation: _ObservationWrite, *, now_text: str) -> dict[str, object]:
    counters = observation.counters
    return {
        "observation_id": counters.observation_id,
        "logical_attempt_id": observation.logical_attempt_id,
        "run_id": observation.run_id,
        "provider": observation.provider,
        "role": observation.role,
        "stage": observation.stage,
        "native_key": observation.native_key,
        "publisher_attempt_id": observation.publisher_attempt_id,
        "source_dispatch_id": observation.source_dispatch_id,
        "source_relative_path": observation.source_relative_path,
        "source_digest": observation.source_digest,
        "source_format": observation.source_format[:80],
        "source_event_ordinal": observation.source_event_ordinal,
        "source_event_offsets": canonical_json(list(observation.source_event_offsets)),
        "capture_complete": 1 if counters.capture_complete else 0,
        "availability": counters.availability,
        "native_payload": counters.native.model_dump_json(),
        "normalized_payload": counters.normalized.model_dump_json(),
        "payload_sha256": canonical_sha256(counters.semantic_payload()),
        "schema_version": USAGE_FACT_SCHEMA_VERSION,
        "normalization_version": counters.normalization_version,
        "import_origin": observation.import_origin,
        "completion_fence_id": observation.completion_fence_id,
        "binding_kind": observation.binding_kind,
        "binding_sha256": observation.binding_sha256,
        "provenance_json": canonical_json(
            {
                **(
                    {
                        "cursor_cumulative": observation.cumulative,
                        "cursor_events": {
                            k: v.model_dump(exclude_none=True) for k, v in observation.parts.items()
                        },
                    }
                    if observation.parts
                    else {}
                ),
                "binding_kind": observation.binding_kind,
                "binding_sha256": observation.binding_sha256,
                "import_origin": observation.import_origin,
                "publisher_attempt_id": observation.publisher_attempt_id,
                "source_digest": observation.source_digest,
                "source_relative_path": observation.source_relative_path,
                "verified_at": now_text,
            }
        ),
        "verified_at": now_text,
        "created_at": now_text,
        "updated_at": now_text,
    }


def _observation_semantic_json(row: sqlite3.Row) -> str:
    native = json.loads(str(row["native_payload"]))
    normalized = json.loads(str(row["normalized_payload"]))
    return canonical_json(
        {
            "schema_version": 1,
            "normalization_version": str(row["normalization_version"]),
            "observation_id": str(row["observation_id"]),
            "availability": str(row["availability"]),
            "capture_complete": bool(row["capture_complete"]),
            "native": native,
            "normalized": normalized,
        }
    )


def _observation_write(
    observation: UsageObservationV1,
    *,
    parts: CursorEvidence | None = None,
    publisher_attempt_id: str,
    import_origin: UsageImportOrigin,
    completion_fence_id: str | None,
    binding_kind: UsageBindingKind,
    binding_sha256: str,
) -> _ObservationWrite:
    return _ObservationWrite(
        parts=parts.events if parts else None,
        cumulative=bool(parts and parts.cumulative),
        counters=UsageObservationCountersV1(
            observation_id=observation.observation_id,
            availability=observation.availability,
            capture_complete=observation.capture_complete,
            native=observation.native,
            normalized=observation.normalized,
        ),
        logical_attempt_id=observation.scheduler_attempt_id,
        run_id=observation.run_id,
        provider=observation.provider,
        role=observation.role,
        stage=observation.stage,
        native_key=observation.native_key,
        publisher_attempt_id=publisher_attempt_id,
        source_dispatch_id=observation.source_dispatch_id,
        source_relative_path=require_relative_usage_path(observation.source_artifact_path),
        source_digest=require_sha256(observation.source_artifact_sha256),
        source_format=observation.source_format,
        source_event_ordinal=observation.source_event_ordinal,
        source_event_offsets=observation.source_event_offsets,
        import_origin=import_origin,
        completion_fence_id=completion_fence_id,
        binding_kind=binding_kind,
        binding_sha256=binding_sha256,
    )


def _provenance(fact: _FactWrite, *, now_text: str) -> str:
    return canonical_json(
        {
            **({"stopped_receipt": fact.stopped_receipt} if fact.stopped_receipt else {}),
            "binding_kind": fact.binding_kind,
            "binding_sha256": fact.binding_sha256,
            "completion_fence_id": fact.completion_fence_id,
            "import_origin": fact.import_origin,
            "publisher_attempt_id": fact.publisher_attempt_id,
            "source_digests": list(fact.source_digests),
            "source_paths": list(fact.source_paths),
            "verified_at": now_text,
        }
    )


def _coverage(
    *,
    observations: list[_ObservationWrite],
    contribution_complete: bool,
    incomplete: bool,
) -> Literal["complete", "partial", "unknown"]:
    if not observations:
        return "unknown"
    if (
        contribution_complete
        and not incomplete
        and all(item.counters.availability == "known" for item in observations)
    ):
        return "complete"
    return "partial"


def _logical_attempt_id(
    effect_kind: str,
    attempt_id: str,
    invocation: Mapping[str, object],
) -> str:
    if effect_kind == RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND:
        source = invocation.get("source_attempt_id")
        if isinstance(source, str) and source:
            return source
    return attempt_id


def _origin(effect_kind: str) -> UsageImportOrigin:
    if effect_kind == RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND:
        return "reconciliation"
    return "ingestion"


def _binding(attempt: sqlite3.Row) -> tuple[UsageBindingKind, str]:
    envelope = attempt["completion_envelope_sha256"]
    if isinstance(envelope, str) and len(envelope) == 64:
        return "completion_envelope", envelope
    return _ledger_binding(attempt["attempt_id"], attempt["status"], _fence(attempt))


def _ledger_binding(
    attempt_id: str, status: str, fence: str | None
) -> tuple[UsageBindingKind, str]:
    import hashlib

    raw = f"ledger\0{attempt_id}\0{status}\0{fence or ''}".encode()
    return "ledger_attempt", hashlib.sha256(raw).hexdigest()


def _fence(attempt: sqlite3.Row) -> str | None:
    fence = attempt["completion_fence_id"]
    if fence is None:
        return None
    text = str(fence)
    return text or None


def _terminal_status(status: str) -> UsageTerminalStatus:
    if status in {"completed", "failed", "cancelled", "uncertain"}:
        return cast(UsageTerminalStatus, status)
    return "uncertain"


def _provider_for_effect(effect_kind: str) -> Literal["cursor", "codex"]:
    if effect_kind == RUN_CURSOR_TURN_EFFECT_KIND:
        return "cursor"
    return "codex"


def _role_for_effect(effect_kind: str) -> Literal["implementer", "reviewer"]:
    from ai_dev_loop.scheduler.domain.codex_contract import CODEX_ATTEMPT_EFFECT_KINDS

    if effect_kind in CODEX_ATTEMPT_EFFECT_KINDS:
        return "reviewer"
    return "implementer"


def _stage_for_effect(effect: sqlite3.Row) -> Literal["initial", "correction", "review"]:
    from ai_dev_loop.scheduler.domain.codex_contract import CODEX_ATTEMPT_EFFECT_KINDS

    effect_kind = str(effect["effect_kind"])
    if effect_kind in CODEX_ATTEMPT_EFFECT_KINDS:
        return "review"
    try:
        payload = json.loads(str(effect["effect_payload"]))
    except (json.JSONDecodeError, TypeError):
        payload = None
    if isinstance(payload, dict):
        turn = payload.get("turn")
        if turn in {"initial", "correction"}:
            return cast(Literal["initial", "correction"], turn)
        iteration = payload.get("iteration")
        if isinstance(iteration, int) and not isinstance(iteration, bool) and iteration > 1:
            return "correction"
    return "initial"


def _stored_coverage(
    value: object,
) -> Literal["complete", "partial", "unknown", "not_applicable"] | None:
    if value in {"complete", "partial", "unknown", "not_applicable"}:
        return cast(Literal["complete", "partial", "unknown", "not_applicable"], value)
    return None


def _rollback_savepoint(conn: sqlite3.Connection, name: str) -> None:
    with suppress(sqlite3.Error):
        conn.execute(f"ROLLBACK TO SAVEPOINT {name}")
    with suppress(sqlite3.Error):
        conn.execute(f"RELEASE SAVEPOINT {name}")
