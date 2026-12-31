"""Read the active historical publication without treating jobs as public."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from typing import Literal, cast

from ai_dev_loop.scheduler.application.contracts import usage_statistics_corrupt
from ai_dev_loop.scheduler.domain.codex_contract import (
    CODEX_ATTEMPT_EFFECT_KINDS,
    IMPLEMENTER_ATTEMPT_EFFECT_KINDS,
)
from ai_dev_loop.scheduler.domain.cursor_contract import RUN_CURSOR_TURN_EFFECT_KIND
from ai_dev_loop.scheduler.domain.token_usage import PublishedUsageContribution
from ai_dev_loop.scheduler.domain.usage_facts import canonical_sha256
from ai_dev_loop.scheduler.domain.usage_publication import (
    HISTORICAL_REVISION,
    publication_coverage,
    receipt_digest,
    revision_digest,
    verify_published_counters,
)

_DIAGNOSTIC_CODE = re.compile(r"^[a-z][a-z0-9_]{0,79}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_MEMBERSHIP_SQL = """
SELECT revision_id, attempt_id, run_id, provider, role, stage, classification, coverage,
       contribution_sha256, original_sha256, diagnostics, session_key, previous_attempt_id,
       configured_model, inference
FROM scheduler_usage_publication_items
WHERE revision_id = ?
ORDER BY attempt_id
"""


def payload_text_sha256(value: object) -> str | None:
    if value is None:
        return None
    return hashlib.sha256(str(value).encode("utf-8")).hexdigest()


def load_active_publication(
    conn: sqlite3.Connection,
    *,
    run_ids: tuple[str, ...] | None = None,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[str, dict[str, sqlite3.Row]] | None:
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "scheduler_usage_publication_active" not in tables:
        return None
    revision_id = authenticate_publication_selection(
        conn,
        checkpoint=checkpoint,
        authenticate_revision=False,
    )
    if revision_id is None:
        return None
    items = load_publication_revision(
        conn,
        revision_id,
        run_ids=run_ids,
        checkpoint=checkpoint,
    )
    return revision_id, items


def authenticate_publication_selection(
    conn: sqlite3.Connection,
    *,
    checkpoint: Callable[[], None] | None = None,
    authenticate_revision: bool = True,
) -> str | None:
    if checkpoint is not None:
        checkpoint()
    active = conn.execute(
        """
        SELECT revision_id, previous_revision_id, generation
        FROM scheduler_usage_publication_active
        WHERE scope = 'all'
        """
    ).fetchone()
    if active is None:
        raise usage_statistics_corrupt()
    generation = int(active["generation"])
    revision_id = None if active["revision_id"] is None else str(active["revision_id"])
    previous = (
        None if active["previous_revision_id"] is None else str(active["previous_revision_id"])
    )
    latest = conn.execute(
        """
        SELECT * FROM scheduler_usage_publication_receipts
        ORDER BY generation DESC, created_at DESC, receipt_id DESC
        LIMIT 1
        """
    ).fetchone()
    if generation == 0:
        if revision_id is not None or previous is not None or latest is not None:
            raise usage_statistics_corrupt()
        return None
    if latest is None or int(latest["generation"]) != generation:
        raise usage_statistics_corrupt()
    authenticate_receipt_identity(latest)
    action = str(latest["action"])
    destination = None if latest["revision_id"] is None else str(latest["revision_id"])
    source = None if latest["previous_revision_id"] is None else str(latest["previous_revision_id"])
    if not _same_revision(previous, source):
        raise usage_statistics_corrupt()
    if revision_id is None:
        if action != "revert" or destination is not None:
            raise usage_statistics_corrupt()
        return None
    if not _same_revision(revision_id, destination):
        raise usage_statistics_corrupt()
    if action == "publish" and destination is None:
        raise usage_statistics_corrupt()
    if authenticate_revision:
        load_publication_revision(conn, revision_id, checkpoint=checkpoint)
    return revision_id


def authenticate_receipt_identity(receipt: sqlite3.Row | Mapping[str, object]) -> None:
    action = str(receipt["action"])
    if action not in {"publish", "revert"}:
        raise usage_statistics_corrupt()
    generation = receipt["generation"]
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
        raise usage_statistics_corrupt()
    expected = receipt_digest(
        action=cast(Literal["publish", "revert"], action),
        source_revision_id=(
            None
            if receipt["previous_revision_id"] is None
            else str(receipt["previous_revision_id"])
        ),
        destination_revision_id=(
            None if receipt["revision_id"] is None else str(receipt["revision_id"])
        ),
        proposal_digest=str(receipt["proposal_digest"]),
        job_id=None if receipt["job_id"] is None else str(receipt["job_id"]),
        generation=generation,
    )
    if str(receipt["receipt_id"]) != expected:
        raise usage_statistics_corrupt()


def load_publication_revision(
    conn: sqlite3.Connection,
    revision_id: str,
    *,
    run_ids: tuple[str, ...] | None = None,
    checkpoint: Callable[[], None] | None = None,
    expected_previous: str | None = None,
) -> dict[str, sqlite3.Row]:
    if checkpoint is not None:
        checkpoint()
    version = conn.execute(
        """
        SELECT * FROM scheduler_usage_publication_versions
        WHERE revision_id = ?
        """,
        (revision_id,),
    ).fetchone()
    if version is None:
        raise usage_statistics_corrupt()
    previous = (
        None if version["previous_revision_id"] is None else str(version["previous_revision_id"])
    )
    if expected_previous is not None and previous != expected_previous:
        raise usage_statistics_corrupt()
    try:
        payload = json.loads(str(version["payload"]))
    except json.JSONDecodeError as exc:
        raise usage_statistics_corrupt() from exc
    if not isinstance(payload, dict):
        raise usage_statistics_corrupt()
    membership = payload.get("membership_digest")
    if not isinstance(membership, str) or _SHA256.fullmatch(membership) is None:
        raise usage_statistics_corrupt()
    expected_revision = revision_digest(
        proposal_digest=str(version["proposal_digest"]),
        input_digest=str(version["input_digest"]),
        base_revision=str(version["base_revision"]),
        attempt_set=str(version["attempt_set_digest"]),
        previous_revision_id=previous,
        membership_digest=membership,
        payload_digest=canonical_sha256(payload),
        algorithm_version=str(version["algorithm_version"]),
    )
    if expected_revision != revision_id:
        raise usage_statistics_corrupt()
    if checkpoint is not None:
        checkpoint()
    membership_rows = conn.execute(_MEMBERSHIP_SQL, (revision_id,)).fetchall()
    expected = payload.get("attempts")
    if (
        not isinstance(expected, int)
        or isinstance(expected, bool)
        or expected != len(membership_rows)
    ):
        raise usage_statistics_corrupt()
    seen: set[str] = set()
    for row in membership_rows:
        if checkpoint is not None:
            checkpoint()
        attempt_id = str(row["attempt_id"])
        if attempt_id in seen:
            raise usage_statistics_corrupt()
        seen.add(attempt_id)
        _authenticate_membership_row(revision_id, row)
        _authenticate_membership_hashes(row)
    if publication_membership_digest(membership_rows) != membership:
        raise usage_statistics_corrupt()
    scoped = None if run_ids is None else set(run_ids)
    items: dict[str, sqlite3.Row] = {}
    if scoped is None:
        payload_rows = conn.execute(
            """
            SELECT * FROM scheduler_usage_publication_items
            WHERE revision_id = ?
            ORDER BY attempt_id
            """,
            (revision_id,),
        ).fetchall()
    elif not scoped:
        payload_rows = []
    else:
        placeholders = ",".join("?" for _ in scoped)
        payload_rows = conn.execute(
            f"""
            SELECT * FROM scheduler_usage_publication_items
            WHERE revision_id = ? AND run_id IN ({placeholders})
            ORDER BY attempt_id
            """,
            (revision_id, *sorted(scoped)),
        ).fetchall()
    for row in payload_rows:
        if checkpoint is not None:
            checkpoint()
        attempt_id = str(row["attempt_id"])
        if attempt_id in items:
            raise usage_statistics_corrupt()
        _verify_payload_hashes(row)
        _authenticate_item(conn, revision_id, row)
        items[attempt_id] = row
    return items


def publication_membership_digest(
    rows: Sequence[Mapping[str, object] | sqlite3.Row],
) -> str:
    payload = [
        {
            "attempt_id": str(row["attempt_id"]),
            "run_id": str(row["run_id"]),
            "provider": row["provider"],
            "role": row["role"],
            "stage": row["stage"],
            "classification": str(row["classification"]),
            "coverage": row["coverage"],
            "contribution_sha256": _membership_payload_digest(
                row, "contribution_payload", "contribution_sha256"
            ),
            "original_sha256": _membership_payload_digest(
                row, "original_payload", "original_sha256"
            ),
            "diagnostics": str(row["diagnostics"]),
            "session_key": row["session_key"],
            "previous_attempt_id": row["previous_attempt_id"],
            "configured_model": row["configured_model"],
            "inference": int(cast(int, row["inference"])),
        }
        for row in sorted(rows, key=lambda item: str(item["attempt_id"]))
    ]
    return canonical_sha256(payload)


def published_contribution(
    row: Mapping[str, object] | sqlite3.Row,
) -> PublishedUsageContribution | None:
    payload = row["contribution_payload"]
    if payload is None:
        return None
    try:
        contribution = PublishedUsageContribution.model_validate_json(str(payload))
    except Exception as exc:
        raise usage_statistics_corrupt() from exc
    provider = row["provider"]
    if provider not in {"cursor", "codex"} or contribution.provider != provider:
        raise usage_statistics_corrupt()
    try:
        verify_published_counters(
            contribution.provider, contribution.native, contribution.normalized
        )
    except ValueError as exc:
        raise usage_statistics_corrupt() from exc
    classification = str(row["classification"])
    expected = "known" if classification == "known" else "partial"
    if classification in {"known", "partial"} and contribution.availability != expected:
        raise usage_statistics_corrupt()
    return contribution


def _membership_payload_digest(
    row: Mapping[str, object] | sqlite3.Row, payload_key: str, hash_key: str
) -> str | None:
    keys = set(row.keys())
    if payload_key in keys:
        return payload_text_sha256(row[payload_key])
    value = row[hash_key]
    if value is None:
        return None
    text = str(value)
    if _SHA256.fullmatch(text) is None:
        raise usage_statistics_corrupt()
    return text


def _authenticate_membership_hashes(row: sqlite3.Row) -> None:
    contribution = row["contribution_sha256"]
    original = row["original_sha256"]
    if contribution is not None and (
        not isinstance(contribution, str) or _SHA256.fullmatch(contribution) is None
    ):
        raise usage_statistics_corrupt()
    if not isinstance(original, str) or _SHA256.fullmatch(original) is None:
        raise usage_statistics_corrupt()


def _verify_payload_hashes(row: sqlite3.Row) -> None:
    if payload_text_sha256(row["contribution_payload"]) != (
        None if row["contribution_sha256"] is None else str(row["contribution_sha256"])
    ):
        raise usage_statistics_corrupt()
    if payload_text_sha256(row["original_payload"]) != str(row["original_sha256"]):
        raise usage_statistics_corrupt()


def _authenticate_membership_row(revision_id: str, row: sqlite3.Row) -> None:
    if str(row["revision_id"]) != revision_id:
        raise usage_statistics_corrupt()
    if not str(row["attempt_id"]) or not str(row["run_id"]):
        raise usage_statistics_corrupt()


def _authenticate_item(conn: sqlite3.Connection, revision_id: str, row: sqlite3.Row) -> None:
    _authenticate_membership_row(revision_id, row)
    attempt_id = str(row["attempt_id"])
    run_id = str(row["run_id"])
    owned = conn.execute(
        """
        SELECT attempt.run_id, effect.effect_kind, effect.effect_payload
        FROM scheduler_attempts AS attempt
        JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
        WHERE attempt.attempt_id = ?
        """,
        (attempt_id,),
    ).fetchone()
    if owned is None or str(owned[0]) != run_id:
        raise usage_statistics_corrupt()
    classification = str(row["classification"])
    coverage = None if row["coverage"] is None else str(row["coverage"])
    if coverage != publication_coverage(classification):
        raise usage_statistics_corrupt()
    inference = row["inference"]
    if inference not in {0, 1}:
        raise usage_statistics_corrupt()
    provider = row["provider"]
    role = row["role"]
    stage = row["stage"]
    if int(inference) == 1:
        expected = _ledger_role(str(owned[1]), owned[2])
        if expected is None or (provider, role, stage) != expected:
            raise usage_statistics_corrupt()
    try:
        original = json.loads(str(row["original_payload"]))
        diagnostics = json.loads(str(row["diagnostics"]))
    except json.JSONDecodeError as exc:
        raise usage_statistics_corrupt() from exc
    if not isinstance(original, dict) or not isinstance(diagnostics, list):
        raise usage_statistics_corrupt()
    if any(
        not isinstance(code, str) or _DIAGNOSTIC_CODE.fullmatch(code) is None
        for code in diagnostics
    ):
        raise usage_statistics_corrupt()
    contribution = published_contribution(row)
    if classification in {"known", "partial"}:
        if contribution is None:
            raise usage_statistics_corrupt()
    elif contribution is not None:
        raise usage_statistics_corrupt()
    session = row["session_key"]
    if session is not None and (not isinstance(session, str) or _SHA256.fullmatch(session) is None):
        raise usage_statistics_corrupt()
    previous = row["previous_attempt_id"]
    if previous is not None:
        if not isinstance(previous, str) or not previous:
            raise usage_statistics_corrupt()
        prior = conn.execute(
            "SELECT run_id FROM scheduler_attempts WHERE attempt_id = ?",
            (previous,),
        ).fetchone()
        if prior is None:
            raise usage_statistics_corrupt()
    model = row["configured_model"]
    if model is not None and (not isinstance(model, str) or not model or len(model) > 256):
        raise usage_statistics_corrupt()
    tables = {
        str(item[0]) for item in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if session is not None and "scheduler_codex_usage_identities" in tables:
        identity = conn.execute(
            """
            SELECT session_key FROM scheduler_codex_usage_identities
            WHERE attempt_id = ?
            """,
            (attempt_id,),
        ).fetchone()
        if identity is not None and str(identity[0]) != session:
            raise usage_statistics_corrupt()


def _same_revision(left: str | None, right: str | None) -> bool:
    normalized_left = None if left in {None, HISTORICAL_REVISION} else left
    normalized_right = None if right in {None, HISTORICAL_REVISION} else right
    return normalized_left == normalized_right


def _ledger_role(effect_kind: str, effect_payload: object) -> tuple[str, str, str] | None:
    payload: dict[str, object] | None
    try:
        parsed = json.loads(str(effect_payload))
    except json.JSONDecodeError:
        parsed = None
    payload = parsed if isinstance(parsed, dict) else None
    if effect_kind in CODEX_ATTEMPT_EFFECT_KINDS:
        return "codex", "reviewer", "review"
    if effect_kind in IMPLEMENTER_ATTEMPT_EFFECT_KINDS:
        stage = (
            "correction"
            if payload is not None and payload.get("turn") == "correction"
            else "initial"
        )
        return "codex", "implementer", stage
    if effect_kind == RUN_CURSOR_TURN_EFFECT_KIND:
        stage = "initial"
        if payload is not None:
            iteration = payload.get("iteration")
            if isinstance(iteration, int) and not isinstance(iteration, bool) and iteration > 1:
                stage = "correction"
        return "cursor", "implementer", stage
    return None
