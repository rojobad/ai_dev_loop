"""Bind the runner's session assertion to authenticated ingestion evidence."""

from __future__ import annotations

import sqlite3

from ai_dev_loop.scheduler.domain.codex_contract import (
    BOOTSTRAP_CODEX_IMPLEMENTER_EFFECT_KIND,
    BOOTSTRAP_CODEX_REVIEW_EFFECT_KIND,
)
from ai_dev_loop.scheduler.domain.codex_usage import CodexBoundary, Scope, endpoint, session_key
from ai_dev_loop.scheduler.domain.token_usage import UsageObservationV1
from ai_dev_loop.scheduler.domain.usage_facts import UsageFactPayloadV1
from ai_dev_loop.scheduler.infrastructure.codex_usage import (
    evidence_digests,
    historical,
    predecessor,
    publish,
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


def materialize(
    conn: sqlite3.Connection,
    *,
    attempt: sqlite3.Row,
    invocation: dict[str, object],
    outcome: dict[str, object],
    observations: tuple[UsageObservationV1, ...],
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
    publish(
        conn,
        CodexBoundary(
            attempt_id=attempt_id,
            run_id=fact.run_id,
            role=fact.role,
            stage=fact.stage,
            dispatch_id=attempt["dispatch_id"],
            fence=attempt["completion_fence_id"],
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
            closed=value is not None and fact.coverage == "complete",
            diagnostic=diagnostic,
        ),
    )
