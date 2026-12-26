"""Codex identity exclusions and content-addressed counter projections."""

from __future__ import annotations

import json
import sqlite3

from pydantic import ValidationError

from ai_dev_loop.scheduler.application.contracts import usage_statistics_corrupt
from ai_dev_loop.scheduler.domain.codex_usage import (
    CodexBoundary,
    CodexRevision,
    attribute,
    session_key,
)
from ai_dev_loop.scheduler.domain.common import payload_sha256
from ai_dev_loop.scheduler.domain.token_usage import UsageObservationV1
from ai_dev_loop.scheduler.domain.usage_facts import canonical_sha256


def seed_historical_identities(conn: sqlite3.Connection) -> None:
    """Freeze only the scheduler's existing role bindings. Never open old artifacts."""
    for run_id, payload, digest in conn.execute(
        """SELECT run_id,state_payload,state_payload_sha256 FROM scheduler_runs
        WHERE EXISTS (SELECT 1 FROM scheduler_attempts a WHERE a.run_id=scheduler_runs.run_id
                      AND component IN ('codex','codex_implementer'))"""
    ):
        if payload_sha256(payload) != digest:
            raise ValueError("invalid scheduler checkpoint digest")
        state = json.loads(payload)
        if state["run_id"] != run_id:
            raise ValueError("scheduler checkpoint identity mismatch")
        checkpoint = state.get("codex") or {}
        for component, role in (("codex", "reviewer"), ("codex_implementer", "implementer")):
            binding = state["context"].get("codex" if role == "reviewer" else role) or {}
            sid = checkpoint.get(f"{role}_session_id") or binding.get("session_id")
            if isinstance(sid, str) and sid.strip():
                # One exact session per role. A completed attempt anchors its
                # precedence over future work, without inferring any counters.
                conn.execute(
                    """INSERT INTO scheduler_codex_usage_identities
                    SELECT attempt_id, ? FROM scheduler_attempts
                    WHERE run_id=? AND component=? AND completion_fence_id IS NOT NULL
                    ORDER BY rowid DESC LIMIT 1""",
                    (session_key(sid), run_id, component),
                )


def historical(conn: sqlite3.Connection, attempt_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM scheduler_codex_usage_legacy WHERE attempt_id=?", (attempt_id,)
        ).fetchone()
        is not None
    )


def last_rollout_boundary(
    conn: sqlite3.Connection, key: str
) -> tuple[CodexBoundary, CodexRevision] | None:
    row = conn.execute(
        """SELECT b.attempt_id FROM scheduler_codex_usage_boundaries b
           JOIN scheduler_codex_usage_revisions r USING(boundary_id)
           JOIN scheduler_codex_usage_active s ON s.revision_id=r.revision_id
           JOIN scheduler_attempts a ON a.attempt_id=b.attempt_id
           WHERE b.session_key=? AND (json_type(b.payload, '$.rollout')='object'
               OR json_type(b.payload, '$.fallback_task')='object')
           ORDER BY a.rowid DESC LIMIT 1""",
        (key,),
    ).fetchone()
    return selected(conn, row[0]) if row else None


def predecessor(conn: sqlite3.Connection, attempt_id: str) -> str | None:
    # One live attempt per run. Within each run ledger insertion precedes
    # publication, even on the same clock tick, dispatch or review iteration.
    # Walk only adopted recovery edges, never unrelated runs or sibling leaves.
    row = conn.execute(
        """
        WITH RECURSIVE lineage(run_id) AS (
            SELECT run_id FROM scheduler_attempts WHERE attempt_id=?
            UNION SELECT source_run_id FROM scheduler_review_recovery_successors
                JOIN lineage ON successor_run_id=lineage.run_id
            UNION SELECT source_run_id FROM scheduler_codex_implementer_recoveries
                JOIN lineage ON successor_run_id=lineage.run_id WHERE status='ready'
            UNION SELECT source_run_id FROM scheduler_cursor_initial_recoveries
                JOIN lineage ON successor_run_id=lineage.run_id WHERE status='ready'
        )
        SELECT a.attempt_id FROM lineage
        JOIN scheduler_attempts a ON a.run_id=lineage.run_id
        JOIN scheduler_attempts current ON current.attempt_id=?
        WHERE a.component=current.component AND a.rowid<current.rowid
        ORDER BY a.rowid DESC LIMIT 1
    """,
        (attempt_id, attempt_id),
    ).fetchone()
    return str(row[0]) if row else None


def evidence_digests(items: tuple[UsageObservationV1, ...]) -> tuple[str, ...]:
    return tuple(
        sorted(
            canonical_sha256(
                (
                    i.semantic_fingerprint(),
                    i.source_artifact_sha256,
                    i.source_artifact_path,
                    i.source_event_ordinal,
                    i.source_format,
                )
            )
            for i in items
        )
    )


def selected(
    conn: sqlite3.Connection, attempt_id: str
) -> tuple[CodexBoundary, CodexRevision] | None:
    row = conn.execute(
        """
        SELECT a.revision_id,r.payload,b.boundary_id,b.payload
        FROM scheduler_codex_usage_active a
        LEFT JOIN scheduler_codex_usage_revisions r ON r.revision_id=a.revision_id
        LEFT JOIN scheduler_codex_usage_boundaries b ON b.boundary_id=r.boundary_id
        WHERE a.attempt_id=?
    """,
        (attempt_id,),
    ).fetchone()
    if not row:
        return None
    # Both public reads and publication (including dependent revisions)
    # resolve persisted attribution here. Incoming publication conflicts are
    # handled separately by publish().
    try:
        revision = CodexRevision.model_validate_json(row[1])
        bound = CodexBoundary.model_validate_json(row[3])
    except ValidationError as exc:
        raise usage_statistics_corrupt() from exc
    if (
        bound.attempt_id != attempt_id
        or bound.digest() != row[2]
        or revision.digest() != row[0]
        or revision.boundary_id != row[2]
    ):
        raise usage_statistics_corrupt()
    return bound, revision


def _select(conn: sqlite3.Connection, bound: CodexBoundary) -> bool:
    prior = selected(conn, bound.previous_attempt_id) if bound.previous_attempt_id else None
    # Recovery edges govern subtraction. Freshness also requires that no
    # earlier authenticated attempt anywhere in the ledger claimed the key.
    reused = (
        bound.bootstrap
        and bound.session_key is not None
        and conn.execute(
            """SELECT 1 FROM scheduler_codex_usage_identities b
        JOIN scheduler_attempts a ON a.attempt_id=b.attempt_id
        JOIN scheduler_attempts target ON target.attempt_id=?
        WHERE b.session_key=? AND a.rowid<target.rowid LIMIT 1""",
            (bound.attempt_id, bound.session_key),
        ).fetchone()
        is not None
    )
    revision = attribute(bound, *(prior or (None, None)), reused_origin=reused)
    conn.execute(
        """INSERT INTO scheduler_codex_usage_revisions VALUES(?,?,?)
        ON CONFLICT(revision_id) DO NOTHING""",
        (revision.digest(), revision.boundary_id, revision.model_dump_json()),
    )
    changed = conn.execute(
        """INSERT INTO scheduler_codex_usage_active VALUES(?,?)
        ON CONFLICT(attempt_id) DO UPDATE SET revision_id=excluded.revision_id
        WHERE revision_id<>excluded.revision_id""",
        (bound.attempt_id, revision.digest()),
    )
    return changed.rowcount == 1


def publish(conn: sqlite3.Connection, bound: CodexBoundary) -> None:
    prior = selected(conn, bound.attempt_id)
    if prior:
        old = prior[0]
        if old == bound:
            return
        if (
            old.source_digest != bound.source_digest
            or old.session_key != bound.session_key
            or old.closed
        ):
            raise ValueError("Codex usage publication conflict")
    conn.execute(
        """INSERT INTO scheduler_codex_usage_boundaries VALUES(?,?,?,?,?)
        ON CONFLICT(boundary_id) DO NOTHING""",
        (
            bound.digest(),
            bound.attempt_id,
            bound.session_key,
            bound.previous_attempt_id,
            bound.model_dump_json(),
        ),
    )
    if bound.session_key:
        remember_identity(conn, bound.attempt_id, bound.session_key)
    _propagate(conn, [bound])


def remember_identity(conn: sqlite3.Connection, attempt_id: str, key: str) -> None:
    """Reject future duplicate origins even while observation writes are pending."""
    inserted = conn.execute(
        """INSERT INTO scheduler_codex_usage_identities VALUES (?,?)
           ON CONFLICT(attempt_id) DO NOTHING""",
        (attempt_id, key),
    )
    if not inserted.rowcount:
        if (
            conn.execute(
                "SELECT session_key FROM scheduler_codex_usage_identities WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()[0]
            != key
        ):
            raise ValueError("conflicting Codex usage identity")
        return
    # A late identity can disprove a previously independent bootstrap.
    pending = []
    for row in conn.execute(
        """SELECT DISTINCT b.attempt_id FROM scheduler_codex_usage_boundaries b
        JOIN scheduler_attempts a ON a.attempt_id=b.attempt_id
        JOIN scheduler_attempts source ON source.attempt_id=?
        WHERE b.session_key=? AND a.rowid>source.rowid""",
        (attempt_id, key),
    ).fetchall():
        later = selected(conn, row[0])
        if later and later[0].bootstrap:
            pending.append(later[0])
    _propagate(conn, pending)


def _propagate(conn: sqlite3.Connection, pending: list[CodexBoundary]) -> None:
    # Propagate only while the selected revision actually changes.
    while pending:
        current = pending.pop()
        if not _select(conn, current):
            continue
        for row in conn.execute(
            """SELECT DISTINCT attempt_id FROM scheduler_codex_usage_boundaries
                WHERE previous_attempt_id=?""",
            (current.attempt_id,),
        ).fetchall():
            successor = selected(conn, row[0])
            if successor and successor[0].previous_attempt_id == current.attempt_id:
                pending.append(successor[0])
