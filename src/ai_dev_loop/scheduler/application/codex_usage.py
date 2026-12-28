"""Bind the runner's session assertion to authenticated ingestion evidence."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime

from ai_dev_loop.scheduler.application.codex_rollout import capture
from ai_dev_loop.scheduler.domain.codex_contract import (
    BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND,
    BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND,
)
from ai_dev_loop.scheduler.domain.codex_usage import (
    CodexBoundary,
    RolloutClosure,
    RolloutInterval,
    Scope,
    StoppedRolloutV1,
    endpoint,
    merge_snapshot,
    session_key,
)
from ai_dev_loop.scheduler.domain.token_usage import ProviderNativeUsage, UsageObservationV1
from ai_dev_loop.scheduler.domain.usage_facts import UsageFactPayloadV1
from ai_dev_loop.scheduler.infrastructure.codex_usage import (
    evidence_digests,
    historical,
    predecessor,
    publish,
)
from ai_dev_loop.scheduler.infrastructure.protected_artifacts import ProtectedArtifactStore
from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
    ReadOnlyProtectedArtifactStore,
)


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
) -> tuple[str, str, str]:
    """Pin the stopped worker's numeric evidence (including absence) before fact writes."""
    sid = invocation.get("reviewer_session_id") or invocation.get("session_id")
    result = capture(invocation, sid, stop=stop) if isinstance(sid, str) and sid else {}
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
        and scope != "turn"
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
    if (
        key
        and outcome.get("usage_rollout")
        and (interrupted or (diagnostic in (None, "codex_missing_boundary") and scope != "turn"))
    ):
        candidate = RolloutInterval.model_validate(outcome["usage_rollout"])
        try:
            if (
                candidate.session_key != key
                or (candidate.prior.model_dump() if candidate.prior else None)
                != invocation.get("usage_prefix")
                or bool(candidate.prior) == bootstrap
            ):
                raise ValueError("unbound rollout")
            if value:
                candidate = RolloutInterval.model_validate(
                    {**candidate.model_dump(), "end": merge_snapshot(candidate.end, value)}
                )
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
            prior = fallback_task.prior
            if (prior.model_dump() if prior else None) != invocation.get("usage_prefix"):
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
