"""Bind the runner's session assertion to authenticated ingestion evidence."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime

from ai_dev_loop.scheduler.application.codex_rollout import (
    capture,
    frozen_cutoff_status,
    turn_id_for_key,
)
from ai_dev_loop.scheduler.domain.codex_attribution import (
    AttributionGap,
    compatible_advance,
    reusable_close,
    revalidate_enriched_point,
)
from ai_dev_loop.scheduler.domain.codex_contract import (
    BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND,
    BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND,
)
from ai_dev_loop.scheduler.domain.codex_usage import (
    CodexBoundary,
    RolloutClosure,
    RolloutInterval,
    RolloutPrefix,
    Scope,
    StoppedRolloutV1,
    endpoint,
    session_key,
)
from ai_dev_loop.scheduler.domain.token_usage import ProviderNativeUsage, UsageObservationV1
from ai_dev_loop.scheduler.domain.usage_facts import UsageFactPayloadV1
from ai_dev_loop.scheduler.infrastructure.codex_usage import (
    evidence_digests,
    historical,
    predecessor,
    publish,
    selected,
    state_after,
)
from ai_dev_loop.scheduler.infrastructure.protected_artifacts import ProtectedArtifactStore
from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
    ReadOnlyProtectedArtifactStore,
)


def _floor_allows_usage(
    floor: ProviderNativeUsage | None, point: ProviderNativeUsage | None
) -> bool:
    return compatible_advance(floor, point)


def _frozen_rollout_match(
    stored: dict[str, object] | None, recaptured: dict[str, object]
) -> dict[str, object] | None:
    raw = recaptured.get("usage_rollout")
    if not isinstance(raw, dict):
        error = recaptured.get("usage_rollout_error")
        if error in {
            "codex_rollout_conflict",
            "codex_rollout_attribution_gap",
            "codex_rollout_global_gap",
        }:
            return None
        return stored if isinstance(stored, dict) else None
    if not isinstance(stored, dict):
        return raw
    frozen = RolloutInterval.model_validate(stored)
    candidate = RolloutInterval.model_validate(raw)
    if (
        candidate.session_key != frozen.session_key
        or candidate.turn_key != frozen.turn_key
        or candidate.prior != frozen.prior
        or candidate.prefix != frozen.prefix
        or candidate.start != frozen.start
        or candidate.stop != frozen.stop
    ):
        return stored
    return raw


def _adopt_frozen_recapture(
    stored: dict[str, object] | None,
    recaptured: dict[str, object],
    *,
    sid: str,
    cutoff: RolloutPrefix | None,
) -> dict[str, object] | None:
    raw = recaptured.get("usage_rollout")
    if isinstance(raw, dict):
        return _frozen_rollout_match(stored, recaptured)
    if not isinstance(stored, dict):
        return None
    error = recaptured.get("usage_rollout_error")
    if (
        cutoff is not None
        and error
        in {
            "codex_rollout_conflict",
            "codex_rollout_attribution_gap",
            "codex_rollout_global_gap",
        }
        and frozen_cutoff_status(sid, cutoff) == "match"
    ):
        return None
    return stored


class _RolloutCoverageGap(Exception):
    """Recapture could not prove a comparable span. This is not an integrity conflict."""


def authenticated_key(
    invocation: dict[str, object], outcome: dict[str, object], *, reviewer: bool
) -> str | None:
    """Use the authenticated runner identity independently of the counters."""
    bootstrap = invocation["effect_kind"] in {
        BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND,
        BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND,
    }
    sid = outcome.get(
        ("bootstrap_session_id" if bootstrap else "resume_session_id") if reviewer else "session_id"
    )
    expected = invocation.get("reviewer_session_id" if reviewer else "session_id")
    if (
        not isinstance(sid, str)
        or not sid.strip()
        or outcome.get("bootstrap_uncertainty_reason")
        or (bool(expected) if bootstrap else expected != sid)
    ):
        return None
    return session_key(sid)


def freeze_stopped_rollout(
    attempt: sqlite3.Row,
    invocation: dict[str, object],
    stop: datetime,
    conn: sqlite3.Connection | None = None,
) -> tuple[str, str, str]:
    """Pin the stopped worker's numeric evidence (including absence) before fact writes."""
    sid = invocation.get("reviewer_session_id") or invocation.get("session_id")
    floor = origin = stdout_close = None
    if conn is not None:
        from ai_dev_loop.scheduler.infrastructure.codex_usage import floor_before_attempt

        floor, origin, stdout_close = floor_before_attempt(conn, str(attempt["attempt_id"]))
    result = (
        capture(
            invocation,
            sid,
            stop=stop,
            floor=floor,
            origin=origin,
            stdout_close=stdout_close,
        )
        if isinstance(sid, str) and sid
        else {}
    )
    launch = attempt["launch_intent_sha256"]
    receipt = StoppedRolloutV1.model_validate(
        {"launch_digest": launch, "stop": stop.isoformat(), **result}
    )
    path = f"usage/stopped/{launch}.json"
    data = receipt.model_dump_json()
    return path, hashlib.sha256(data.encode()).hexdigest(), data


def stopped_rollout(
    artifacts: ProtectedArtifactStore, attempt: sqlite3.Row, row: sqlite3.Row
) -> dict[str, object]:
    # The pending ledger entry commits before publication. A retry can
    # complete that publication, never adopt bytes found at the launch path.
    launch = attempt["launch_intent_sha256"]
    path = f"usage/stopped/{launch}.json"
    if json.loads(row["source_paths"]) != [path]:
        return {}
    (digest,) = json.loads(row["source_digests"])
    pending = json.loads(row["provenance_json"]).get("stopped_receipt")
    if pending is not None:
        if (
            len(pending) > 16384
            or hashlib.sha256(pending.encode()).hexdigest() != digest
            or StoppedRolloutV1.model_validate_json(pending).launch_digest != launch
            or row["logical_attempt_id"] != attempt["attempt_id"]
            or row["publisher_attempt_id"] != attempt["attempt_id"]
        ):
            raise ValueError("unbound stopped rollout")
        artifacts.publish_or_verify_bytes(
            attempt["run_id"], path, pending.encode(), max_bytes=16384
        )
    receipt = StoppedRolloutV1.model_validate_json(
        ReadOnlyProtectedArtifactStore(artifacts.artifact_root).read_verified_bytes(
            attempt["run_id"], path, expected_sha256=digest, max_bytes=16384
        )
    )
    if receipt.launch_digest != launch:
        raise ValueError("invalid stopped rollout")
    return receipt.model_dump(mode="json")


def materialize(
    conn: sqlite3.Connection,
    *,
    attempt: sqlite3.Row,
    invocation: dict[str, object],
    outcome: dict[str, object],
    observations: tuple[UsageObservationV1, ...],
    frozen: dict[str, object] | None = None,
) -> None:
    attempt_id = str(attempt["attempt_id"])
    if historical(conn, attempt_id):
        return
    row = conn.execute(
        "SELECT * FROM scheduler_usage_attempt_facts WHERE logical_attempt_id=?", (attempt_id,)
    ).fetchone()
    fact = UsageFactPayloadV1.model_validate_json(row["fact_payload"])
    if fact.settlement_status in ("pending", "conflict"):
        return
    bootstrap = invocation["effect_kind"] in {
        BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND,
        BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND,
    }
    key = authenticated_key(invocation, outcome, reviewer=fact.role == "reviewer")
    digest = outcome.get("events_sha256")
    scope: Scope = "unverified"
    if outcome.get("usage_counter_scope") == "session":
        scope = "session"
    elif outcome.get("usage_counter_scope") == "turn":
        scope = "turn"
    items = sorted(observations, key=lambda i: i.source_event_ordinal)
    ordinal = items[-1].source_event_ordinal if items else 0
    diagnostic = None
    value = None
    if (
        invocation["effect_kind"] == BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND
        and fact.role == "implementer"
        and not outcome.get("session_id")
        and not invocation.get("session_id")
        and not items
        and not fact.observation_ids
        and outcome.get("run_id") == fact.run_id
        and outcome.get("usage_limit") is True
        and outcome.get("bootstrap_uncertainty_reason") == "missing_identity"
        and outcome.get("output_incomplete") is False
        and outcome.get("worktree_unchanged") is True
        and outcome.get("work_observed") is False
        and outcome.get("wait_intent_sha256")
        and attempt["completion_fence_id"]
        and attempt["completion_envelope_sha256"]
    ):
        diagnostic = "codex_no_session_quota"
    elif not key or outcome.get("usage_session_key") != key:
        diagnostic = "codex_session_unverified"
        key = None
    elif (
        not attempt["completion_fence_id"]
        or not attempt["completion_envelope_sha256"]
        or not digest
        or outcome.get("run_id") != fact.run_id
        or tuple(sorted(i.observation_id for i in items)) != fact.observation_ids
        or any(
            i.source_artifact_sha256 != digest
            or i.source_artifact_path != outcome.get("events_path")
            or i.source_format != "codex-exec-jsonl-v1"
            or i.native_key != str(i.source_event_ordinal)
            for i in items
        )
    ):
        diagnostic = "codex_source_mismatch"
    elif not items:
        diagnostic = "codex_missing_boundary"
    elif scope == "unverified":
        diagnostic = "codex_scope_unverified"
    else:
        try:
            value = endpoint([i.native for i in items], scope)
        except ValueError:
            diagnostic = "codex_invalid_counters"
    rollout = None
    interrupted = (
        frozen is not None
        and not outcome
        and not attempt["completion_envelope_sha256"]
        and attempt["status"] in {"uncertain", "cancelled"}
    )
    if interrupted and not bootstrap:
        # Only the pre-existing authenticated resume binding can supply identity.
        sid = invocation.get("reviewer_session_id" if fact.role == "reviewer" else "session_id")
        if isinstance(sid, str) and sid:
            key = session_key(sid)
            outcome = frozen or {}
    if (
        key
        and (scope != "turn" or not items)
        and outcome.get("usage_rollout_error")
        in ("codex_rollout_global_gap", "codex_rollout_attribution_gap", "codex_rollout_conflict")
    ):
        diagnostic = str(outcome["usage_rollout_error"])
        value = None
    if (
        not items
        and key
        and outcome.get("usage_rollout_error")
        in (
            "codex_rollout_budget",
            "codex_rollout_unverified",
            "codex_rollout_missing",
            "codex_rollout_unsafe",
            "codex_rollout_corrupt",
        )
    ):
        diagnostic = str(outcome["usage_rollout_error"])
    previous_id = predecessor(conn, attempt_id)
    prior = selected(conn, previous_id) if previous_id else None
    floor_state = state_after(conn, previous_id) if previous_id else None
    floor = floor_state.floor if floor_state is not None else None
    origin = None
    stdout_close = None
    if prior is not None and floor_state is not None:
        bound = prior[0]
        origin = reusable_close(
            scope=bound.scope,
            closed=bound.closed,
            rollout_end=bound.rollout.end if bound.rollout is not None else None,
            value=bound.value,
            state=floor_state,
        )
        if (
            origin is not None
            and bound.closed
            and bound.rollout is None
            and bound.fallback_task is None
        ):
            stdout_close = origin
    stored_rollout = outcome.get("usage_rollout")
    if key and (not items) and scope == "turn":
        sid = outcome.get("session_id") or invocation.get("session_id")
        if isinstance(sid, str) and sid:
            cutoff = None
            stored_interval = None
            if isinstance(stored_rollout, dict):
                stored_interval = RolloutInterval.model_validate(stored_rollout)
                cutoff = stored_interval.prefix
            elif isinstance(outcome.get("usage_fallback_task"), dict):
                cutoff = RolloutClosure.model_validate(outcome["usage_fallback_task"]).prefix
            turn = (
                turn_id_for_key(sid, cutoff, stored_interval.turn_key)
                if cutoff is not None and stored_interval is not None
                else None
            )
            if turn is not None and stored_interval is not None:
                recaptured = capture(
                    invocation,
                    sid,
                    start=datetime.fromisoformat(stored_interval.start),
                    stop=datetime.fromisoformat(stored_interval.stop),
                    turn=turn,
                    has_stdout=False,
                    floor=floor,
                    origin=origin,
                    stdout_close=stdout_close,
                    cutoff=cutoff,
                )
                adopted = _adopt_frozen_recapture(
                    stored_rollout if isinstance(stored_rollout, dict) else None,
                    recaptured,
                    sid=sid,
                    cutoff=cutoff,
                )
                if adopted is not None:
                    stored_rollout = adopted
                    outcome = {**outcome, "usage_rollout": adopted}
                elif recaptured.get("usage_rollout_error") and not stored_rollout:
                    outcome = {**outcome, **recaptured}
                elif (
                    stored_rollout
                    and adopted is None
                    and recaptured.get("usage_rollout_error")
                    in {
                        "codex_rollout_conflict",
                        "codex_rollout_attribution_gap",
                        "codex_rollout_global_gap",
                    }
                ):
                    stored_rollout = None
                    outcome = {
                        **outcome,
                        "usage_rollout_error": recaptured.get("usage_rollout_error"),
                    }
    if (
        key
        and stored_rollout
        and (
            interrupted
            or (diagnostic in (None, "codex_missing_boundary") and (scope != "turn" or not items))
        )
    ):
        candidate = RolloutInterval.model_validate(stored_rollout)
        try:
            if (
                candidate.session_key != key
                or (candidate.prior.model_dump() if candidate.prior else None)
                != invocation.get("usage_prefix")
                or bool(candidate.prior) == bootstrap
            ):
                raise ValueError("unbound rollout")
            sid = outcome.get("session_id") or invocation.get("session_id")
            # Looking up a rollout key does not authenticate a turn missing
            # from stdout. Preserve a gap the worker could not bridge.
            if (
                stdout_close is not None
                and invocation.get("usage_prefix_gap")
                and not candidate.complete
            ):
                origin = stdout_close = None
            extra_origin = (
                origin is not None
                and candidate.base.cached_input_tokens is None
                and origin.cached_input_tokens is not None
                and origin.input_tokens == candidate.base.input_tokens
                and origin.output_tokens == candidate.base.output_tokens
            )
            crossed = floor is not None and not _floor_allows_usage(floor, candidate.base)
            origin_ready = origin is not None
            recapture_turn = (
                turn_id_for_key(sid, candidate.prefix, candidate.turn_key)
                if isinstance(sid, str) and sid
                else None
            )
            if (
                isinstance(sid, str)
                and sid
                and recapture_turn is not None
                and (extra_origin or crossed or origin_ready)
            ):
                recaptured = capture(
                    invocation,
                    sid,
                    start=datetime.fromisoformat(candidate.start),
                    stop=datetime.fromisoformat(candidate.stop),
                    turn=recapture_turn,
                    has_stdout=bool(value) and scope == "session",
                    stdout_endpoint=value if scope == "session" else None,
                    floor=floor,
                    origin=origin,
                    stdout_close=stdout_close,
                    cutoff=candidate.prefix,
                )
                recapture_error = recaptured.get("usage_rollout_error")
                adopted = _adopt_frozen_recapture(
                    candidate.model_dump(mode="json"),
                    recaptured,
                    sid=sid,
                    cutoff=candidate.prefix,
                )
                if adopted is not None:
                    candidate = RolloutInterval.model_validate(adopted)
                elif recapture_error == "codex_rollout_conflict":
                    raise ValueError("enriched endpoint contradicts retained constraints")
                elif recapture_error in {
                    "codex_rollout_attribution_gap",
                    "codex_rollout_global_gap",
                }:
                    raise _RolloutCoverageGap(str(recapture_error))
                elif adopted is None and recapture_error:
                    raise ValueError("frozen recapture contradicted stored interval")
            if value:
                try:
                    enriched = revalidate_enriched_point(
                        candidate.end,
                        value,
                        base=candidate.base,
                        last=candidate.local_increment,
                        previous=candidate.first_local if candidate.count == 2 else None,
                        origin=origin,
                    )
                except AttributionGap as exc:
                    raise ValueError("enriched endpoint contradicts retained constraints") from exc
                candidate = RolloutInterval.model_validate(
                    {**candidate.model_dump(), "end": enriched}
                )
        except _RolloutCoverageGap as exc:
            diagnostic = str(exc)
            value = None
            rollout = None
        except ValueError:
            diagnostic = "codex_rollout_conflict"
            value = None
        else:
            rollout = candidate
            scope = "session"
            value = candidate.end
            ordinal = candidate.count
            diagnostic = None
            if not digest:
                digest = candidate.prefix.sha256
    fallback_base = None
    fallback_task = None
    if value and not rollout and scope == "session":
        base = outcome.get("usage_rollout_base") or invocation.get("usage_prefix_base")
        if not bootstrap and invocation.get("usage_prefix_gap"):
            diagnostic = "codex_rollout_attribution_gap"
            value = None
        elif not bootstrap and base:
            fallback_base = ProviderNativeUsage.model_validate(base)
        if value and fact.coverage == "complete" and outcome.get("usage_fallback_task"):
            fallback_task = RolloutClosure.model_validate(outcome["usage_fallback_task"])
            fallback_prior = fallback_task.prior
            if (fallback_prior.model_dump() if fallback_prior else None) != invocation.get(
                "usage_prefix"
            ):
                raise ValueError("unbound fallback task")
    publish(
        conn,
        CodexBoundary(
            attempt_id=attempt_id,
            run_id=fact.run_id,
            role=fact.role,
            stage=fact.stage,
            dispatch_id=attempt["dispatch_id"],
            fence=row["completion_fence_id"] if interrupted else attempt["completion_fence_id"],
            envelope=attempt["completion_envelope_sha256"],
            bootstrap=bootstrap,
            previous_attempt_id=predecessor(conn, attempt_id),
            session_key=key,
            scope=scope,
            ordinal=ordinal,
            source_digest=digest if isinstance(digest, str) and digest else None,
            fact_digest=row["payload_sha256"],
            observations=fact.observation_ids,
            evidence_digests=evidence_digests(observations),
            value=value,
            first_snapshot=items[0].native
            if scope == "session" and len(items) > 1 and value
            else None,
            rollout=rollout,
            fallback_base=fallback_base,
            fallback_task=fallback_task,
            launch_digest=attempt["launch_intent_sha256"] if rollout or fallback_task else None,
            closed=rollout.endpoint_closed
            if rollout
            else value is not None and fact.coverage == "complete",
            diagnostic=diagnostic,
        ),
    )
