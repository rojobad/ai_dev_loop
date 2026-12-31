"""Bind an SDK observation to the exact journal, native run and publishing worker."""

from __future__ import annotations

import json

from ai_dev_loop.scheduler.application.cursor_sdk_journal import authenticate_sdk_recovery_journal
from ai_dev_loop.scheduler.domain.cursor_contract import (
    RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND,
    cursor_sdk_attempt_journal_rel,
    cursor_sdk_attempt_metadata_rel,
    cursor_sdk_reconciliation_record_rel,
)
from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV1
from ai_dev_loop.scheduler.domain.token_usage import (
    CursorEventBatch,
    CursorEvidence,
    NormalizedUsage,
    ProviderNativeUsage,
    UsageObservationV1,
    cursor_event_union,
    cursor_extends,
    cursor_reasoning_fits,
    normalize_cursor_usage,
)
from ai_dev_loop.scheduler.infrastructure.paths import resolve_run_relative_path
from ai_dev_loop.scheduler.infrastructure.protected_artifacts import ProtectedArtifactError
from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
    ReadOnlyProtectedArtifactStore,
)


def direct_unsent(
    artifacts: ReadOnlyProtectedArtifactStore,
    invocation: dict[str, object],
    outcome: dict[str, object],
) -> bool:
    if outcome.get("failure_kind") == "cursor_sdk_creation_readiness_hold":
        try:
            source = str(invocation["attempt_id"])
            journal = cursor_sdk_attempt_journal_rel(source)
            if (
                outcome["journal_path"] != journal
                or outcome["attempt_id"] != source
                or outcome["run_id"] != invocation["run_id"]
                or outcome.get("native_run_id")
                or outcome.get("usage_observations")
            ):
                return False
            records = authenticate_sdk_recovery_journal(
                resolve_run_relative_path(artifacts.run_root(str(invocation["run_id"])), journal),
                expected_sha256=str(outcome["journal_sha256"]),
                expected_binding={
                    key: str(invocation[key])
                    for key in (
                        "attempt_id",
                        "dispatch_id",
                        "agent_id",
                        "conversation_owner_run_id",
                        "conversation_key",
                        "prompt_sha256",
                    )
                },
            )
            return (
                records[0]["schema_version"] == 2
                and records[-1].get("failure_kind") == outcome["failure_kind"]
                and records[-1]["outcome"] == "failed"
                and _no_send(records)
            )
        except (OSError, KeyError, ValueError, TypeError, ProtectedArtifactError):
            return False
    return unsent_preflight(outcome)


def unsent_preflight(outcome: dict[str, object]) -> bool:
    return outcome.get("failure_kind") == "cursor_sdk_preflight_failed" and not any(
        outcome.get(field)
        for field in (
            "native_run_id",
            "journal_path",
            "journal_sha256",
            "usage_observations",
            "events_stored_bytes",
        )
    )


def _no_send(records: tuple[dict[str, object], ...]) -> bool:
    return all(
        r["kind"] not in ("send_intent", "native_run_bound") and not r.get("native_run_id")
        for r in records
    )


def discovery_receipt(invocation: dict[str, object], native: str, usage: object) -> bytes:
    """Bind a unique post-baseline discovery and its finished read to this worker."""
    from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageDiscovery
    from ai_dev_loop.scheduler.domain.usage_facts import canonical_sha256

    binding = {
        key: invocation[key]
        for key in (
            "run_id",
            "attempt_id",
            "dispatch_id",
            "source_attempt_id",
            "source_dispatch_id",
            "agent_id",
            "source_journal_sha256",
            "prompt_sha256",
        )
    }
    return (
        SdkUsageDiscovery(
            binding=canonical_sha256({**binding, "candidate_run_ids": [native]}),
            native=normalize_cursor_usage(usage)[0] if usage is not None else None,
        )
        .model_dump_json(exclude_none=False)
        .encode()
    )


def verify_sdk_usage(
    artifacts: ReadOnlyProtectedArtifactStore,
    observation: UsageObservationV1,
    invocation: dict[str, object],
    outcome: dict[str, object],
    metadata: bytes,
    observation_digest: str,
) -> None:
    if (
        observation.source_artifact_path
        != cursor_sdk_attempt_metadata_rel(
            int(str(invocation["iteration"])), observation.publisher_attempt_id
        )
        or observation.source_artifact_path != outcome["metadata_path"]
        or observation.source_artifact_sha256 != outcome["metadata_sha256"]
    ):
        raise ValueError("SDK usage metadata mismatch")
    _verify_sdk_run(
        artifacts,
        invocation,
        outcome,
        json.loads(metadata),
        source=observation.scheduler_attempt_id,
        publisher=observation.publisher_attempt_id,
        native=observation.native_key,
        run=observation.run_id,
        dispatch=observation.source_dispatch_id,
        observation=observation,
        observation_digest=observation_digest,
    )


def _verify_sdk_run(
    artifacts: ReadOnlyProtectedArtifactStore,
    invocation: dict[str, object],
    outcome: dict[str, object],
    capture: dict[str, object],
    *,
    source: str,
    publisher: str,
    native: str,
    run: str,
    dispatch: str,
    observation: UsageObservationV1 | None = None,
    observation_digest: str | None = None,
) -> None:
    """Check send authority and native identity even for a conflict without counters."""
    reconciliation = invocation["effect_kind"] == RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND
    agent = invocation["agent_id"]
    journal = cursor_sdk_attempt_journal_rel(source)
    digest = (
        invocation.get("source_journal_sha256") if reconciliation else outcome.get("journal_sha256")
    )
    path = invocation.get("source_journal_path") if reconciliation else outcome.get("journal_path")
    if (
        not native
        or not agent
        or not isinstance(digest, str)
        or path != journal
        or invocation["attempt_id"] != publisher
        or outcome["attempt_id"] != publisher
        or invocation["run_id"] != run
        or outcome["run_id"] != run
        or capture["agent_id"] != agent
        or capture["native_run_id"] != native
        or outcome.get("agent_id", agent) != agent
        or outcome.get("native_run_id", native) != native
        or invocation.get("source_attempt_id", publisher) != source
        or invocation.get("source_dispatch_id", invocation["dispatch_id"]) != dispatch
    ):
        raise ValueError("SDK usage identity mismatch")
    records = authenticate_sdk_recovery_journal(
        resolve_run_relative_path(artifacts.run_root(run), journal),
        expected_sha256=digest,
        expected_binding={
            "attempt_id": source,
            "dispatch_id": dispatch,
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
    baseline = records[0]["run_ids"]
    handles = [r["native_run_id"] for r in records if r["kind"] == "native_run_bound"]
    if (
        not isinstance(baseline, list)
        or not any(r["kind"] == "send_intent" for r in records)
        or native in baseline
        or (handles != [native] and (handles or not reconciliation))
        or any(r.get("native_run_id", native) != native for r in records)
        or (
            not reconciliation
            and records[-1].get("usage_observation_sha256", observation_digest)
            != observation_digest
        )
    ):
        raise ValueError("SDK run mismatch")
    if reconciliation:
        # A timed-out read has no operational recovery record. Require the
        # journal handle or the exact discovery frozen before replay.
        if (
            outcome.get("failure_kind") == "cursor_sdk_reconciliation_failed"
            and outcome.get("usage_replay_interrupted") is True
            and not outcome.get("reconciliation_record_path")
            and observation is not None
            and not observation.capture_complete
            and observation.availability == "partial"
            and (observation.source_event_offsets or capture.get("usage"))
        ):
            if handles == [native]:
                return
            if (
                not handles
                and not invocation.get("native_run_id")
                and not invocation.get("abort_requested")
                and isinstance(outcome.get("usage_discovery_sha256"), str)
                and artifacts.read_verified_bytes(
                    run,
                    f"usage/discovery/{publisher}.json",
                    expected_sha256=str(outcome["usage_discovery_sha256"]),
                    max_bytes=16384,
                )
                == discovery_receipt(invocation, native, capture.get("usage"))
            ):
                return
            raise ValueError("SDK discovery mismatch")
        relative = cursor_sdk_reconciliation_record_rel(source, publisher)
        if outcome["reconciliation_record_path"] != relative:
            raise ValueError("SDK publisher mismatch")
        record = CursorSdkReconciliationRecordV1.model_validate_json(
            artifacts.read_verified_bytes(
                run,
                relative,
                expected_sha256=str(outcome["reconciliation_record_sha256"]),
                max_bytes=1024 * 1024,
            )
        )
        if (
            record.usage_observation_sha256 not in (None, observation_digest)
            or (observation is None)
            != bool(record.usage_conflict_metadata_sha256 or record.usage_invalid_metadata_sha256)
            or record.source_attempt_id != source
            or record.reconciliation_attempt_id != publisher
            or record.reconciliation_dispatch_id != invocation["dispatch_id"]
            or record.source_dispatch_id != dispatch
            or record.conversation_key != invocation["conversation_key"]
            or record.conversation_owner_run_id != invocation["conversation_owner_run_id"]
            or tuple(baseline) != record.baseline_run_ids
            or record.agent_id != agent
            or record.native_run_id != native
            or record.candidate_run_ids != (native,)
            or record.source_journal_sha256 != digest
            or record.source_journal_path != journal
            or record.prompt_sha256 != invocation["prompt_sha256"]
            or record.run_id != run
        ):
            raise ValueError("SDK reconciliation mismatch")


def interrupted_sdk_usage(
    artifacts: ReadOnlyProtectedArtifactStore,
    invocation: dict[str, object],
    outcome: dict[str, object],
    *,
    publisher: str,
    source: str,
    dispatch: str,
    run_id: str,
    event_parts: CursorEvidence,
) -> UsageObservationV1 | None:
    """The stopped worker's sealed journal is pinned by its envelope or recovery intent."""
    from ai_dev_loop.scheduler.domain.cursor_usage import SdkUsageCheckpoint
    from ai_dev_loop.scheduler.domain.token_usage import (
        usage_observation_id,
    )
    from ai_dev_loop.scheduler.domain.usage_facts import canonical_sha256

    # Check the logical owner before setting flags. A rejected offset may
    # leave no observation on which the caller could verify this binding.
    if (
        invocation.get("source_attempt_id", invocation["attempt_id"]) != source
        or invocation.get("source_dispatch_id", invocation["dispatch_id"]) != dispatch
        or invocation["run_id"] != run_id
    ):
        raise ValueError("unbound Cursor checkpoint")
    relative = cursor_sdk_attempt_journal_rel(source)
    digest = (
        invocation.get("source_journal_sha256")
        if publisher != source
        else outcome.get("journal_sha256")
    )
    if not isinstance(digest, str):
        return None
    if publisher != invocation["attempt_id"] or (
        publisher != source
        and (
            invocation.get("source_journal_path") != relative
            or invocation.get("effect_kind") != RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND
        )
    ):
        raise ValueError("unbound Cursor journal publisher")
    raw = artifacts.read_verified_bytes(
        run_id, relative, expected_sha256=digest, max_bytes=1024 * 1024
    )
    if b'"usage_checkpoint"' not in raw and b'"usage_observation_sha256"' not in raw:
        return None
    records = authenticate_sdk_recovery_journal(
        resolve_run_relative_path(artifacts.run_root(run_id), relative),
        expected_sha256=digest,
        expected_binding={
            "attempt_id": source,
            "dispatch_id": dispatch,
            **{
                key: str(invocation[key])
                for key in (
                    "agent_id",
                    "conversation_owner_run_id",
                    "conversation_key",
                    "prompt_sha256",
                )
            },
        },
    )
    native = next((r["native_run_id"] for r in records if r["kind"] == "native_run_bound"), None)
    baseline = records[0]["run_ids"]
    if (
        not isinstance(native, str)
        or not native
        or not isinstance(baseline, list)
        or not any(r["kind"] == "send_intent" for r in records)
        or native in baseline
        or any(r.get("native_run_id", native) != native for r in records)
    ):
        return None
    pinned = records[-1].get("usage_observation_sha256")
    if isinstance(pinned, str):
        from ai_dev_loop.scheduler.application.token_usage_capture import (
            MAX_USAGE_OBSERVATION_BYTES,
        )
        from ai_dev_loop.scheduler.domain.token_usage import usage_observation_rel

        identity = usage_observation_id(
            provider="cursor", role="implementer", scheduler_attempt_id=source, native_key=native
        )
        published = UsageObservationV1.model_validate_json(
            artifacts.read_verified_bytes(
                run_id,
                usage_observation_rel(identity),
                expected_sha256=pinned,
                max_bytes=MAX_USAGE_OBSERVATION_BYTES,
            )
        )
        if (
            published.observation_id != identity
            or published.scheduler_attempt_id != source
            or published.publisher_attempt_id != source
            or published.source_dispatch_id != dispatch
            or published.run_id != run_id
            or published.source_artifact_path
            != cursor_sdk_attempt_metadata_rel(int(str(invocation["iteration"])), source)
        ):
            raise ValueError("unbound SDK publication")
        metadata = json.loads(
            artifacts.read_verified_bytes(
                run_id,
                published.source_artifact_path,
                expected_sha256=published.source_artifact_sha256,
                max_bytes=1024 * 1024,
            )
        )
        if metadata["agent_id"] != invocation["agent_id"] or metadata["native_run_id"] != native:
            raise ValueError("unbound SDK metadata")
        sdk_event_parts(metadata, published, event_parts)
        return published
    key = canonical_sha256([source, dispatch, native])
    batch = CursorEventBatch()
    active = False
    for line in raw.splitlines():
        kind = json.loads(line)["kind"]
        if kind != "usage_checkpoint":
            active = kind == "native_run_bound"
            continue
        item = SdkUsageCheckpoint.model_validate_json(line)
        if not active or item.binding != key:
            raise ValueError("unbound SDK checkpoint")
        batch.add(item.offset_key, item.native.model_dump() if item.native else None, recorded=True)
    parts = batch.parts
    event_parts.conflict = batch.conflict
    event_parts.invalid = batch.invalid
    if not parts:
        return None
    _, value, normalized = cursor_event_union({}, parts)
    event_parts.events.update(parts)
    return UsageObservationV1(
        observation_id=usage_observation_id(
            provider="cursor", role="implementer", scheduler_attempt_id=source, native_key=native
        ),
        run_id=run_id,
        provider="cursor",
        role="implementer",
        stage="initial" if invocation["iteration"] == 1 else "correction",
        scheduler_attempt_id=source,
        publisher_attempt_id=publisher,
        source_dispatch_id=dispatch,
        native_key=native,
        source_artifact_path=relative,
        source_artifact_sha256=digest,
        source_format="cursor-sdk-journal-usage-v1",
        source_event_ordinal=1,
        source_event_offsets=tuple(parts),
        capture_complete=False,
        availability="partial",
        native=value,
        normalized=normalized,
    )


def restore_publication(
    artifacts: ReadOnlyProtectedArtifactStore,
    invocation: dict[str, object],
    outcome: dict[str, object],
    *,
    source: str,
    dispatch: str,
    run: str,
) -> dict[str, object]:
    """Restore only evidence pinned before the reconciliation crash."""
    from ai_dev_loop.scheduler.application.token_usage_capture import MAX_USAGE_OBSERVATION_BYTES
    from ai_dev_loop.scheduler.domain.token_usage import usage_observation_id, usage_observation_rel

    publisher = str(invocation["attempt_id"])
    if (
        invocation["effect_kind"] != RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND
        or invocation["run_id"] != run
        or invocation["source_attempt_id"] != source
        or invocation["source_dispatch_id"] != dispatch
    ):
        raise ValueError("unbound reconciliation publication")
    relative = cursor_sdk_reconciliation_record_rel(source, publisher)
    if outcome.get("reconciliation_record_path") != relative:
        return outcome
    row = CursorSdkReconciliationRecordV1.model_validate_json(
        artifacts.read_verified_bytes(
            run,
            relative,
            expected_sha256=str(outcome["reconciliation_record_sha256"]),
            max_bytes=1024 * 1024,
        )
    )
    diagnostic_digest = row.usage_conflict_metadata_sha256 or row.usage_invalid_metadata_sha256
    if diagnostic_digest and row.native_run_id:
        metadata = json.loads(
            artifacts.read_verified_bytes(
                run,
                cursor_sdk_attempt_metadata_rel(int(str(invocation["iteration"])), publisher),
                expected_sha256=diagnostic_digest,
                max_bytes=1024 * 1024,
            )
        )
        _verify_sdk_run(
            artifacts,
            invocation,
            outcome,
            metadata,
            source=source,
            publisher=publisher,
            native=row.native_run_id,
            run=run,
            dispatch=dispatch,
        )
        totals, invalid = _metadata_totals(metadata)
        batch = _metadata_events(metadata)
        if row.usage_invalid_metadata_sha256:
            if totals or batch.parts or batch.conflict or not (invalid or batch.invalid):
                raise ValueError("unconfirmed invalid SDK usage")
            return {**outcome, "usage_diagnostics": ["invalid_cursor_usage_evidence"]}
        if len(totals) < 2 and not batch.conflict:
            raise ValueError("unconfirmed SDK usage conflict")
        return {**outcome, "usage_diagnostics": ["conflicting_cursor_usage_evidence"]}
    digest = row.usage_observation_sha256
    if not digest or not row.native_run_id:
        return outcome
    identity = usage_observation_id(
        provider="cursor",
        role="implementer",
        scheduler_attempt_id=source,
        native_key=row.native_run_id,
    )
    for path in (usage_observation_rel(identity), f"usage/revisions/{digest[:2]}/{digest}.json"):
        try:
            data = artifacts.read_verified_bytes(
                run, path, expected_sha256=digest, max_bytes=MAX_USAGE_OBSERVATION_BYTES
            )
        except ProtectedArtifactError:
            continue
        item = UsageObservationV1.model_validate_json(data)
        return {
            **outcome,
            "metadata_path": item.source_artifact_path,
            "metadata_sha256": item.source_artifact_sha256,
            "usage_observations": [{"path": path, "sha256": digest}],
            "usage_capture": {
                "contribution_complete": item.capture_complete,
                "completed_contributions": 1,
                "observed_contributions": 1,
            },
        }
    raise ValueError("missing pinned SDK observation")


def confirmed_unsent(
    artifacts: ReadOnlyProtectedArtifactStore,
    invocation: dict[str, object],
    outcome: dict[str, object],
    source: str,
    dispatch: str,
) -> bool:
    """A completed inventory and a v2 journal preceding any send are both required."""
    from ai_dev_loop.scheduler.domain.cursor_sdk_recovery import CursorSdkReconciliationRecordV2

    if (
        invocation.get("effect_kind") != RECONCILE_CURSOR_SDK_RUN_EFFECT_KIND
        or invocation.get("native_run_id")
        or (not invocation.get("abort_requested") and outcome.get("native_run_id"))
        or outcome.get("usage_observations")
        or not outcome.get("reconciliation_record_path")
    ):
        return False
    publisher = str(invocation["attempt_id"])
    run = str(invocation["run_id"])
    abort = invocation.get("abort_requested") is True
    path = cursor_sdk_reconciliation_record_rel(source, publisher, schema_version=1 if abort else 2)
    if outcome["reconciliation_record_path"] != path:
        return False
    try:
        data = artifacts.read_verified_bytes(
            run,
            path,
            expected_sha256=str(outcome["reconciliation_record_sha256"]),
            max_bytes=1024 * 1024,
        )
        record = (
            CursorSdkReconciliationRecordV1.model_validate_json(data)
            if abort
            else CursorSdkReconciliationRecordV2.model_validate_json(data)
        )
        journal = cursor_sdk_attempt_journal_rel(source)
        binding = {
            key: str(invocation[key])
            for key in (
                "agent_id",
                "conversation_owner_run_id",
                "conversation_key",
                "prompt_sha256",
            )
        }
        if (
            record.outcome != ("abort_reconciled" if abort else "prompt_unsent")
            or (not abort and (record.native_run_id or record.candidate_run_ids))
            or record.run_id != run
            or outcome["run_id"] != run
            or outcome["attempt_id"] != publisher
            or record.reconciliation_attempt_id != publisher
            or record.reconciliation_dispatch_id != invocation["dispatch_id"]
            or record.source_attempt_id != source
            or invocation["source_attempt_id"] != source
            or record.source_dispatch_id != dispatch
            or invocation["source_dispatch_id"] != dispatch
            or any(getattr(record, key) != value for key, value in binding.items())
            or record.source_journal_path != journal
            or invocation["source_journal_path"] != journal
            or record.source_journal_sha256 != invocation["source_journal_sha256"]
        ):
            return False
        records = authenticate_sdk_recovery_journal(
            resolve_run_relative_path(artifacts.run_root(run), journal),
            expected_sha256=record.source_journal_sha256,
            expected_binding={**binding, "attempt_id": source, "dispatch_id": dispatch},
        )
        baseline = records[0]["run_ids"]
        return (
            records[0]["schema_version"] == 2
            and isinstance(baseline, list)
            and tuple(sorted(baseline)) == record.baseline_run_ids
            and _no_send(records)
        )
    except (OSError, KeyError, ValueError, TypeError, ProtectedArtifactError):
        return False


def _metadata_totals(
    metadata: dict[str, object],
) -> tuple[list[tuple[ProviderNativeUsage, NormalizedUsage]], bool]:
    from ai_dev_loop.scheduler.application.token_usage_capture import validated_cursor_totals

    rejected = False
    candidates: list[object] = []
    for key, flag in (("get_run_usage", "get_run_usage_rejected"), ("usage", "usage_rejected")):
        if metadata.get(flag) is True:
            # Sanitized counters can look valid after redaction. Keep the
            # capture rejection instead of treating the candidate as a total.
            rejected = True
            continue
        if metadata.get(key) is not None:
            candidates.append(metadata[key])
    totals, invalid = validated_cursor_totals(tuple(candidates), recorded=True)
    return totals, invalid or rejected


def _metadata_events(metadata: dict[str, object]) -> CursorEventBatch:
    from ai_dev_loop.scheduler.domain.usage_facts import canonical_sha256

    events = metadata.get("stream_usage")
    if not isinstance(events, list):
        raise ValueError("missing Cursor events")
    batch = CursorEventBatch()
    for event in events:
        offset = event["offset"]
        if isinstance(offset, str) and 0 < len(offset) <= 512 and event["ordinal"] >= 1:
            # A rejected reading must still retire its offset. Sanitized
            # counters alone can look valid after redacting a bad category.
            batch.add(
                canonical_sha256(offset),
                None if event.get("rejected") is True else event.get("usage"),
                recorded=True,
            )
        else:
            batch.invalid = True
    return batch


def sdk_event_parts(
    metadata: dict[str, object], item: UsageObservationV1, evidence: CursorEvidence
) -> None:
    """Retain offsets even when the same publisher also read a cumulative result."""
    from ai_dev_loop.scheduler.domain.usage_facts import canonical_sha256

    totals, invalid = _metadata_totals(metadata)
    evidence.invalid = invalid
    conflict = len(totals) > 1
    if conflict and (
        not item.source_event_offsets or item.capture_complete or item.availability != "partial"
    ):
        raise ValueError("conflicting cumulative Cursor counters")
    cumulative = bool(
        len(totals) == 1
        and totals[0][0].total_tokens == item.native.total_tokens
        and cursor_extends(totals[0][0], item.native, promote=True)
    )
    # Offsets identify accepted events only. A cumulative-only observation
    # can still have rejected stream readings in its verified metadata.
    batch = (
        _metadata_events(metadata)
        if item.source_event_offsets or "stream_usage" in metadata
        else CursorEventBatch()
    )
    if not item.source_event_offsets:
        if batch.parts or batch.conflict:
            raise ValueError("unbound Cursor events")
        evidence.invalid |= batch.invalid
        evidence.cumulative = cumulative
        return
    offsets = set(item.source_event_offsets)
    parts = batch.parts
    if batch.conflict:
        conflict = True
        cumulative = False
    aggregate = cursor_event_union({}, parts)[1]
    if len(totals) == 1 and (
        not cursor_reasoning_fits(parts, totals[0][0])
        or not cursor_extends(aggregate, totals[0][0], promote=True)
    ):
        conflict = True
        cumulative = False
    if (
        set(parts) != {canonical_sha256(offset) for offset in offsets}
        or (conflict and item.capture_complete)
        or not (
            cursor_extends(aggregate, item.native, promote=True)
            if cumulative
            else aggregate == item.native
        )
    ):
        raise ValueError("unbound Cursor events")
    evidence.invalid |= batch.invalid
    evidence.conflict = conflict
    evidence.events.update(parts)
    evidence.cumulative = cumulative
