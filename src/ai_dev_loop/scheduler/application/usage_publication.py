"""Publish, resume, and revert immutable historical usage revisions."""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from dataclasses import replace
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Literal, cast

import jsonschema  # type: ignore[import-untyped]
from pydantic import ValidationError as PydanticValidationError

from ai_dev_loop.errors import ValidationError as AppValidationError
from ai_dev_loop.paths import schema_path
from ai_dev_loop.scheduler.application.contracts import (
    SchedulerEngineError,
    SchedulerEngineErrorKind,
)
from ai_dev_loop.scheduler.application.usage_recalculate import (
    UsageRecalculateRequest,
    evaluate_usage_recalculate,
)
from ai_dev_loop.scheduler.domain.common import encode_utc_instant
from ai_dev_loop.scheduler.domain.usage_facts import canonical_json, canonical_sha256
from ai_dev_loop.scheduler.domain.usage_publication import (
    HISTORICAL_REVISION,
    PublicationReceipt,
    attempt_set_digest,
    contribution_from_attempt,
    publication_coverage,
    receipt_digest,
    revision_digest,
    verify_published_counters,
)
from ai_dev_loop.scheduler.domain.usage_recalculate import RecalculateAttempt, RecalculateReceipt
from ai_dev_loop.scheduler.infrastructure.paths import default_artifact_root, default_engine_db_path
from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
    ReadOnlyProtectedArtifactStore,
)
from ai_dev_loop.scheduler.infrastructure.sqlite_store import (
    USAGE_PUBLICATION_SCHEMA_VERSION,
    SqliteSchedulerStore,
)
from ai_dev_loop.scheduler.infrastructure.usage_publication import (
    authenticate_publication_selection,
    authenticate_receipt_identity,
    load_active_publication,
    load_publication_revision,
    payload_text_sha256,
    publication_membership_digest,
)


class UsageRecalculateBarrier(Exception):
    """Deterministic interruption used by isolated publication tests."""


def run_usage_publication(
    request: UsageRecalculateRequest,
    *,
    db_path: Path | None = None,
    artifact_root: Path | None = None,
    now: datetime | None = None,
    barrier: str | None = None,
) -> PublicationReceipt:
    database = db_path or default_engine_db_path()
    if not database.is_file():
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.NOT_FOUND,
            "scheduler database not found",
        )
    artifacts = ReadOnlyProtectedArtifactStore(artifact_root or default_artifact_root())
    moment = now or datetime.now(tz=UTC)
    if request.mode == "revert":
        return _revert(database, request, moment)
    return _apply_or_resume(database, artifacts, request, moment, barrier)


def _apply_or_resume(
    database: Path,
    artifacts: ReadOnlyProtectedArtifactStore,
    request: UsageRecalculateRequest,
    moment: datetime,
    barrier: str | None,
) -> PublicationReceipt:
    readonly = _open_admitted(database)
    request = _frozen_resume_selection(readonly, request)
    preview: RecalculateReceipt | None = None
    captured: tuple[int, str | None] | None = None
    if request.mode == "apply":
        if request.expected_digest is None:
            raise AppValidationError("usage recalculate apply requires --expected-digest")
        _require_apply_algorithm(readonly, request)
        durable = _durable_apply_retry(
            readonly,
            request.expected_digest,
            mode="apply",
            algorithm_version=_requested_algorithm(request),
        )
        if durable is not None:
            return durable
        preview = _full_preview(readonly, artifacts, request)
        _require_interrupted_apply_bounds(readonly, request)
        if preview.proposal_digest != request.expected_digest:
            _conflict_interrupted_approval(database, request.expected_digest)
        _require_publishable(preview, request.expected_digest)
        captured = _selection_binding(readonly)
        _authenticate_publication_base(readonly)
    else:
        durable = _durable_resume_retry(readonly, request)
        if durable is not None:
            return durable
        _admit_resume(readonly, request)
    store = SqliteSchedulerStore(database)
    store.usage_recalculate_barrier = barrier
    _checkpoint_write(database)
    writer_token: str | None = None
    job_id: str | None = None
    try:
        if request.mode == "apply":
            assert preview is not None and captured is not None
            durable = _durable_apply_retry(
                store,
                preview.proposal_digest,
                mode="apply",
                algorithm_version=preview.algorithm_version,
            )
            if durable is not None:
                return durable
            _maybe_barrier(store, "before_job_create")
            job_id, writer_token = _prepare_job(store, request, preview, moment, captured)
            _validate_job_binding(store, job_id, writer_token, preview, request)
        else:
            job_id, writer_token, completed = _resume_job(store, request)
            if completed is not None:
                return completed
            preview = _full_preview(store, artifacts, request)
            assert writer_token is not None
            _validate_resume_sources(store, job_id, writer_token, preview, request)
        assert job_id is not None and writer_token is not None and preview is not None
        _build_candidates(store, artifacts, request, job_id, preview, writer_token)
        return _publish_job(store, artifacts, request, job_id, preview, moment, writer_token)
    except UsageRecalculateBarrier:
        if job_id is not None and writer_token is not None:
            _release_writer(store, job_id, writer_token)
        raise
    except Exception:
        if job_id is not None and writer_token is not None:
            _release_writer(store, job_id, writer_token)
        raise


def _revert(
    database: Path,
    request: UsageRecalculateRequest,
    moment: datetime,
) -> PublicationReceipt:
    readonly = _open_admitted(database)
    target = request.revert_revision
    expected = request.expected_digest
    if target is None or expected is None:
        raise AppValidationError("usage recalculate revert requires a revision and digest")
    with readonly.begin_read() as conn:
        active = _active_row(conn)
        current = None if active["revision_id"] is None else str(active["revision_id"])
        if current is None:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate revert has no active publication",
            )
        if target != current:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate revert target is obsolete or foreign",
            )
        version_row = conn.execute(
            """
            SELECT * FROM scheduler_usage_publication_versions
            WHERE revision_id = ?
            """,
            (current,),
        ).fetchone()
        if version_row is None:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION,
                "usage publication revision is missing",
            )
        if str(version_row["proposal_digest"]) != expected:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate revert digest does not match the active publication",
            )
        if _dependent_descendants(conn, current):
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate revert blocked by dependent later attempts; create a new preview",
            )
        authenticate_publication_selection(conn)
        load_active_publication(conn)
        previous = (
            None
            if version_row["previous_revision_id"] is None
            else str(version_row["previous_revision_id"])
        )
        restore = None if previous in {None, HISTORICAL_REVISION} else previous
        if restore is not None:
            load_publication_revision(conn, restore)
    store = SqliteSchedulerStore(database)
    _checkpoint_write(database)
    with store.begin_immediate() as conn:
        active = _active_row(conn)
        current = None if active["revision_id"] is None else str(active["revision_id"])
        generation = int(active["generation"])
        if current is None or target != current:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate revert target is obsolete or foreign",
            )
        version_row = conn.execute(
            """
            SELECT * FROM scheduler_usage_publication_versions
            WHERE revision_id = ?
            """,
            (current,),
        ).fetchone()
        if version_row is None:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION,
                "usage publication revision is missing",
            )
        if str(version_row["proposal_digest"]) != expected:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate revert digest does not match the active publication",
            )
        authenticate_publication_selection(conn)
        load_publication_revision(conn, current)
        if _dependent_descendants(conn, current):
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate revert blocked by dependent later attempts; create a new preview",
            )
        previous = (
            None
            if version_row["previous_revision_id"] is None
            else str(version_row["previous_revision_id"])
        )
        restore = None if previous in {None, HISTORICAL_REVISION} else previous
        if restore is not None:
            load_publication_revision(conn, restore)
        now_text = encode_utc_instant(moment)
        next_generation = generation + 1
        conn.execute(
            """
            UPDATE scheduler_usage_publication_active
            SET revision_id = ?, previous_revision_id = ?, generation = ?, updated_at = ?
            WHERE scope = 'all'
            """,
            (restore, current, next_generation, now_text),
        )
        receipt = PublicationReceipt(
            mode="revert",
            algorithm_version=cast(
                Literal["history-recalculate-v1", "history-recalculate-codex-rollouts-v1"],
                str(version_row["algorithm_version"]),
            ),
            job_status="completed",
            revision_id=restore,
            previous_revision_id=current,
            proposal_digest=str(version_row["proposal_digest"]),
            input_digest=str(version_row["input_digest"]),
            base_revision=str(version_row["base_revision"]),
            attempt_set_digest=str(version_row["attempt_set_digest"]),
            published=restore is not None,
            diagnostics=("reverted",),
            original_known_total=None,
            corrected_known_total=None,
        )
        _insert_receipt(
            conn,
            receipt,
            action="revert",
            job_id=None,
            generation=next_generation,
            now_text=now_text,
        )
    _checkpoint_write(database)
    return receipt


def _open_admitted(database: Path) -> SqliteSchedulerStore:
    store = SqliteSchedulerStore.open_readonly(database)
    with store.begin_read() as conn:
        if SqliteSchedulerStore._user_version(conn) < USAGE_PUBLICATION_SCHEMA_VERSION:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.SCHEMA,
                "usage publication requires schema 24",
            )
    return store


def _full_preview(
    store: SqliteSchedulerStore,
    artifacts: ReadOnlyProtectedArtifactStore,
    request: UsageRecalculateRequest,
) -> RecalculateReceipt:
    evaluation = UsageRecalculateRequest(
        mode="check",
        scope="all",
        batch_size=request.max_attempts,
        offset=0,
        max_attempts=request.max_attempts,
        include_codex_rollouts=request.include_codex_rollouts,
    )
    return evaluate_usage_recalculate(store, artifacts, evaluation)


def _require_publishable(preview: RecalculateReceipt, expected: str | None) -> None:
    if expected is None:
        raise AppValidationError("usage recalculate apply requires --expected-digest")
    if preview.proposal_digest != expected:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate digest does not match the approved proposal",
        )
    if not preview.fit_to_publish or not preview.inventory_complete:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate proposal is not fit to publish",
        )
    if preview.summary.active > 0 or preview.summary.conflict > 0 or preview.summary.pending > 0:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate refused incompatible activity or conflict",
        )
    _require_publishable_counters(preview)


def _require_publishable_counters(preview: RecalculateReceipt) -> None:
    for item in preview.attempts:
        if item.classification not in {"known", "partial"} or item.corrected.total_tokens is None:
            continue
        if item.provider not in {"cursor", "codex"}:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate proposal is missing provider counters",
            )
        if item.corrected_native is None or item.corrected_normalized is None:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate proposal is missing provider counters",
            )
        try:
            verify_published_counters(
                item.provider, item.corrected_native, item.corrected_normalized
            )
        except ValueError as exc:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate proposal category arithmetic is invalid",
            ) from exc
        if item.corrected_normalized.total_tokens != item.corrected.total_tokens:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate proposal category arithmetic is invalid",
            )


def _selection_binding(store: SqliteSchedulerStore) -> tuple[int, str | None]:
    with store.begin_read() as conn:
        authenticate_publication_selection(conn)
        active = _active_row(conn)
        return int(active["generation"]), (
            None if active["revision_id"] is None else str(active["revision_id"])
        )


def _authenticate_publication_base(store: SqliteSchedulerStore) -> None:
    with store.begin_read() as conn:
        authenticate_publication_selection(conn)


def _requested_algorithm(request: UsageRecalculateRequest) -> str:
    return (
        "history-recalculate-codex-rollouts-v1"
        if request.include_codex_rollouts
        else "history-recalculate-v1"
    )


def _require_apply_algorithm(store: SqliteSchedulerStore, request: UsageRecalculateRequest) -> None:
    expected = request.expected_digest
    if expected is None:
        return
    algorithm = _requested_algorithm(request)
    with store.begin_read() as conn:
        rows = conn.execute(
            """
            SELECT algorithm_version, status
            FROM scheduler_usage_recalculate_jobs
            WHERE expected_digest = ? OR proposal_digest = ?
            ORDER BY created_at DESC
            """,
            (expected, expected),
        ).fetchall()
        receipts = conn.execute(
            """
            SELECT payload FROM scheduler_usage_publication_receipts
            WHERE proposal_digest = ? AND action = 'publish'
            """,
            (expected,),
        ).fetchall()
    for row in rows:
        if str(row["algorithm_version"]) != algorithm:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate apply algorithm does not match the approved proposal",
            )
    for receipt in receipts:
        try:
            payload = json.loads(str(receipt["payload"]))
        except json.JSONDecodeError as exc:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION,
                "usage publication receipt is invalid",
            ) from exc
        if not isinstance(payload, dict):
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION,
                "usage publication receipt is invalid",
            )
        stored = payload.get("algorithm_version")
        if stored is not None and not isinstance(stored, str):
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION,
                "usage publication receipt is invalid",
            )
        if stored not in {None, algorithm}:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate apply algorithm does not match the stored receipt",
            )


def _durable_apply_retry(
    store: SqliteSchedulerStore,
    proposal_digest: str,
    *,
    mode: Literal["apply", "resume"],
    algorithm_version: str,
) -> PublicationReceipt | None:
    with store.begin_read() as conn:
        job = conn.execute(
            """
            SELECT * FROM scheduler_usage_recalculate_jobs
            WHERE proposal_digest = ? AND status = 'completed'
            ORDER BY updated_at DESC LIMIT 1
            """,
            (proposal_digest,),
        ).fetchone()
        receipt = conn.execute(
            """
            SELECT * FROM scheduler_usage_publication_receipts
            WHERE proposal_digest = ? AND action = 'publish'
            ORDER BY created_at DESC LIMIT 1
            """,
            (proposal_digest,),
        ).fetchone()
        if job is None and receipt is None:
            return None
        if job is None or receipt is None:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CORRUPTION,
                "usage publication receipt is invalid",
            )
        if str(job["algorithm_version"]) != algorithm_version:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate apply algorithm does not match the approved proposal",
            )
        return _frozen_transition_receipt(conn, job=job, receipt=receipt, mode=mode)


def _durable_resume_retry(
    store: SqliteSchedulerStore, request: UsageRecalculateRequest
) -> PublicationReceipt | None:
    job_id = request.resume_job_id
    if job_id is None:
        raise AppValidationError("usage recalculate resume requires a job id")
    with store.begin_read() as conn:
        job = _job_row(conn, job_id)
        _require_resume_bounds(job, request)
        _require_completed_job_for_publish_receipt(conn, job)
        if str(job["status"]) == "conflict":
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate resume requires a new proposal",
            )
        if str(job["status"]) != "completed":
            return None
        receipt = conn.execute(
            """
            SELECT * FROM scheduler_usage_publication_receipts
            WHERE job_id = ? AND action = 'publish'
            ORDER BY created_at DESC LIMIT 1
            """,
            (job_id,),
        ).fetchone()
        return _frozen_transition_receipt(conn, job=job, receipt=receipt, mode="resume")


def _frozen_transition_receipt(
    conn: sqlite3.Connection,
    *,
    job: sqlite3.Row | None,
    receipt: sqlite3.Row | None,
    mode: Literal["apply", "resume"],
) -> PublicationReceipt:
    if receipt is None:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is missing",
        )
    if job is None or str(job["status"]) != "completed":
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is invalid",
        )
    try:
        authenticate_receipt_identity(receipt)
    except SchedulerEngineError as exc:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is invalid",
        ) from exc
    if str(receipt["action"]) != "publish":
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is invalid",
        )
    revision_id = None if receipt["revision_id"] is None else str(receipt["revision_id"])
    if revision_id is None:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is missing",
        )
    version = conn.execute(
        "SELECT * FROM scheduler_usage_publication_versions WHERE revision_id = ?",
        (revision_id,),
    ).fetchone()
    if version is None:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication revision is missing",
        )
    load_publication_revision(conn, revision_id)
    try:
        payload = json.loads(str(receipt["payload"]))
        version_payload = json.loads(str(version["payload"]))
    except json.JSONDecodeError as exc:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is invalid",
        ) from exc
    if not isinstance(payload, dict) or not isinstance(version_payload, dict):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is invalid",
        )
    stored = _validate_stored_receipt(payload)
    if (
        stored.mode not in {"apply", "resume"}
        or stored.job_status != "completed"
        or stored.published is not True
        or payload.get("mode") not in {"apply", "resume"}
        or payload.get("job_status") != "completed"
        or payload.get("published") is not True
        or payload.get("job_id") != (None if receipt["job_id"] is None else str(receipt["job_id"]))
        or payload.get("revision_id") != revision_id
        or payload.get("proposal_digest") != str(version["proposal_digest"])
        or payload.get("input_digest") != str(version["input_digest"])
        or payload.get("base_revision") != str(version["base_revision"])
        or payload.get("attempt_set_digest") != str(version["attempt_set_digest"])
        or payload.get("fit_to_publish") is not True
        or payload.get("inventory_complete") is not True
        or payload.get("schema_version") != 1
        or not isinstance(payload.get("algorithm_version"), str)
        or payload.get("algorithm_version")
        not in {"history-recalculate-v1", "history-recalculate-codex-rollouts-v1"}
        or payload.get("algorithm_version") != str(job["algorithm_version"])
        or payload.get("scope") != "all"
    ):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is invalid",
        )
    version_previous = (
        None if version["previous_revision_id"] is None else str(version["previous_revision_id"])
    )
    receipt_previous = (
        None if receipt["previous_revision_id"] is None else str(receipt["previous_revision_id"])
    )
    original_total = _optional_total(version_payload.get("original_known_total"))
    corrected_total = _optional_total(version_payload.get("corrected_known_total"))
    if (
        str(receipt["proposal_digest"]) != str(version["proposal_digest"])
        or str(payload.get("proposal_digest")) != str(version["proposal_digest"])
        or str(payload.get("input_digest")) != str(version["input_digest"])
        or str(payload.get("base_revision")) != str(version["base_revision"])
        or str(payload.get("attempt_set_digest")) != str(version["attempt_set_digest"])
        or str(payload.get("revision_id")) != revision_id
        or not _same_revision(receipt_previous, version_previous)
        or not _same_revision(
            None
            if payload.get("previous_revision_id") is None
            else str(payload.get("previous_revision_id")),
            version_previous,
        )
        or payload.get("job_id") != (None if receipt["job_id"] is None else str(receipt["job_id"]))
        or _optional_total(payload.get("original_known_total")) != original_total
        or _optional_total(payload.get("corrected_known_total")) != corrected_total
    ):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is invalid",
        )
    if (
        str(job["proposal_digest"]) != str(version["proposal_digest"])
        or str(job["input_digest"]) != str(version["input_digest"])
        or str(job["base_revision"]) != str(version["base_revision"])
        or str(job["attempt_set_digest"]) != str(version["attempt_set_digest"])
        or str(job["expected_digest"]) != str(version["proposal_digest"])
        or str(job["algorithm_version"]) != str(version["algorithm_version"])
        or str(version["algorithm_version"]) != str(payload.get("algorithm_version"))
        or str(job["job_id"]) != (None if receipt["job_id"] is None else str(receipt["job_id"]))
        or not _same_revision(_optional_text(job["selection_revision"]), version_previous)
        or int(receipt["generation"]) != int(job["selection_generation"]) + 1
    ):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication job does not match its receipt",
        )
    try:
        current = authenticate_publication_selection(conn)
    except SchedulerEngineError as exc:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is invalid",
        ) from exc
    effective = current == revision_id
    return PublicationReceipt(
        mode=mode,
        algorithm_version=cast(
            Literal["history-recalculate-v1", "history-recalculate-codex-rollouts-v1"],
            str(job["algorithm_version"]),
        ),
        job_id=str(job["job_id"]),
        job_status="completed",
        revision_id=revision_id,
        previous_revision_id=version_previous,
        proposal_digest=str(version["proposal_digest"]),
        input_digest=str(version["input_digest"]),
        base_revision=str(version["base_revision"]),
        attempt_set_digest=str(version["attempt_set_digest"]),
        published=effective,
        diagnostics=("already_published",) if effective else ("withdrawn",),
        original_known_total=original_total,
        corrected_known_total=corrected_total,
        fit_to_publish=True,
        inventory_complete=True,
    )


def _frozen_resume_selection(
    store: SqliteSchedulerStore, request: UsageRecalculateRequest
) -> UsageRecalculateRequest:
    if request.mode != "resume" or request.resume_job_id is None:
        return request
    with store.begin_read() as conn:
        job = _job_row(conn, request.resume_job_id)
    frozen = str(job["algorithm_version"]) == "history-recalculate-codex-rollouts-v1"
    if request.include_codex_rollouts and request.include_codex_rollouts != frozen:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate --resume cannot change the original proposal",
        )
    return replace(request, include_codex_rollouts=frozen)


def _admit_resume(store: SqliteSchedulerStore, request: UsageRecalculateRequest) -> None:
    job_id = request.resume_job_id
    if job_id is None:
        raise AppValidationError("usage recalculate resume requires a job id")
    with store.begin_read() as conn:
        job = _job_row(conn, job_id)
        _require_resume_bounds(job, request)
        _require_completed_job_for_publish_receipt(conn, job)
        if str(job["status"]) == "conflict":
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate resume requires a new proposal",
            )


def _prepare_job(
    store: SqliteSchedulerStore,
    request: UsageRecalculateRequest,
    preview: RecalculateReceipt,
    moment: datetime,
    captured: tuple[int, str | None],
) -> tuple[str, str]:
    now_text = encode_utc_instant(moment)
    digest = attempt_set_digest(preview.attempts, preview.algorithm_version)
    with store.begin_immediate() as conn:
        active = _active_row(conn)
        generation = int(active["generation"])
        selection = None if active["revision_id"] is None else str(active["revision_id"])
        if generation != captured[0] or selection != captured[1]:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate job selection is stale; create a new proposal",
            )
        existing = conn.execute(
            """
            SELECT job_id, status, expected_digest, batch_size, max_attempts,
                   selection_generation, selection_revision
            FROM scheduler_usage_recalculate_jobs
            WHERE proposal_digest = ? AND status IN ('running', 'stopped')
            ORDER BY created_at DESC LIMIT 1
            """,
            (preview.proposal_digest,),
        ).fetchone()
        if existing is not None:
            if (
                int(existing["batch_size"]) != request.batch_size
                or int(existing["max_attempts"]) != request.max_attempts
            ):
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CONFLICT,
                    "usage recalculate repeated apply bounds do not match the job",
                )
            if (
                int(existing["selection_generation"]) != generation
                or _optional_text(existing["selection_revision"]) != selection
            ):
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CONFLICT,
                    "usage recalculate job selection is stale; create a new proposal",
                )
            token = _claim_writer(conn, str(existing["job_id"]))
            return str(existing["job_id"]), token
        job_id = uuid.uuid4().hex
        token = uuid.uuid4().hex
        conn.execute(
            """
            INSERT INTO scheduler_usage_recalculate_jobs(
                job_id, scope, status, batch_size, max_attempts, algorithm_version,
                expected_digest, input_digest, proposal_digest, base_revision,
                attempt_set_digest, selection_generation, selection_revision,
                high_water, snapshot_count, writer_token, writer_pid, diagnostic_codes,
                created_at, updated_at
            ) VALUES (?, 'all', 'running', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, '[]', ?, ?)
            """,
            (
                job_id,
                request.batch_size,
                request.max_attempts,
                preview.algorithm_version,
                request.expected_digest,
                preview.input_digest,
                preview.proposal_digest,
                preview.base_revision,
                digest,
                generation,
                selection,
                len(preview.attempts),
                token,
                os.getpid(),
                now_text,
                now_text,
            ),
        )
        for ordinal, item in enumerate(preview.attempts):
            conn.execute(
                """
                INSERT INTO scheduler_usage_recalculate_items(
                    job_id, ordinal, attempt_id, run_id, status, candidate_payload,
                    diagnostic_codes
                ) VALUES (?, ?, ?, ?, 'pending', NULL, '[]')
                """,
                (job_id, ordinal, item.attempt_id, item.run_id),
            )
        return job_id, token


def _resume_job(
    store: SqliteSchedulerStore,
    request: UsageRecalculateRequest,
) -> tuple[str, str | None, PublicationReceipt | None]:
    job_id = request.resume_job_id
    if job_id is None:
        raise AppValidationError("usage recalculate resume requires a job id")
    with store.begin_immediate() as conn:
        job = _job_row(conn, job_id)
        _require_resume_bounds(job, request)
        _require_completed_job_for_publish_receipt(conn, job)
        status = str(job["status"])
        if status == "conflict":
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate resume requires a new proposal",
            )
        if status == "completed":
            receipt = conn.execute(
                """
                SELECT * FROM scheduler_usage_publication_receipts
                WHERE job_id = ? AND action = 'publish'
                ORDER BY created_at DESC LIMIT 1
                """,
                (job_id,),
            ).fetchone()
            return (
                job_id,
                None,
                _frozen_transition_receipt(conn, job=job, receipt=receipt, mode="resume"),
            )
        token = _claim_writer(conn, job_id)
        conn.execute(
            """
            UPDATE scheduler_usage_recalculate_jobs
            SET status = 'running', updated_at = ?
            WHERE job_id = ? AND writer_token = ? AND status IN ('running', 'stopped')
            """,
            (encode_utc_instant(datetime.now(tz=UTC)), job_id, token),
        )
    return job_id, token, None


def _validate_resume_sources(
    store: SqliteSchedulerStore,
    job_id: str,
    writer_token: str,
    preview: RecalculateReceipt,
    request: UsageRecalculateRequest,
) -> None:
    _validate_job_binding(store, job_id, writer_token, preview, request)


def _validate_job_binding(
    store: SqliteSchedulerStore,
    job_id: str,
    writer_token: str,
    preview: RecalculateReceipt,
    request: UsageRecalculateRequest,
) -> None:
    stale: str | None = None
    with store.begin_read() as conn:
        job = _job_row(conn, job_id)
        if job["writer_token"] != writer_token:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.BUSY,
                "usage recalculate job already has a writer",
            )
        try:
            authenticate_publication_selection(conn)
        except SchedulerEngineError:
            stale = "selection_changed"
        if stale is None and not _job_matches_preview(job, preview, request):
            stale = "proposal_changed"
        if stale is None:
            active = _active_row(conn)
            selection = None if active["revision_id"] is None else str(active["revision_id"])
            if (
                int(job["selection_generation"]) != int(active["generation"])
                or _optional_text(job["selection_revision"]) != selection
            ):
                stale = "selection_changed"
        if stale is None:
            conflicted = conn.execute(
                """
                SELECT COUNT(*) FROM scheduler_usage_recalculate_items
                WHERE job_id = ? AND status = 'conflict'
                """,
                (job_id,),
            ).fetchone()[0]
            if int(conflicted):
                stale = "candidate_invalid"
    if stale is None:
        return
    _mark_conflict(store, job_id, writer_token, stale)
    raise SchedulerEngineError(
        SchedulerEngineErrorKind.CONFLICT,
        "usage recalculate resume requires a new proposal"
        if stale in {"proposal_changed", "candidate_invalid"}
        else "usage recalculate job selection is stale; create a new proposal",
    )


def _job_matches_preview(
    job: sqlite3.Row,
    preview: RecalculateReceipt,
    request: UsageRecalculateRequest,
) -> bool:
    digest = attempt_set_digest(preview.attempts, preview.algorithm_version)
    expected = (
        preview.proposal_digest if request.expected_digest is None else request.expected_digest
    )
    return (
        str(job["expected_digest"]) == expected
        and str(job["proposal_digest"]) == preview.proposal_digest
        and str(job["input_digest"]) == preview.input_digest
        and str(job["base_revision"]) == preview.base_revision
        and str(job["attempt_set_digest"]) == digest
        and str(job["algorithm_version"]) == preview.algorithm_version
        and int(job["batch_size"]) == request.batch_size
        and int(job["max_attempts"]) == request.max_attempts
        and int(job["snapshot_count"]) == len(preview.attempts)
    )


def _build_candidates(
    store: SqliteSchedulerStore,
    artifacts: ReadOnlyProtectedArtifactStore,
    request: UsageRecalculateRequest,
    job_id: str,
    preview: RecalculateReceipt,
    writer_token: str,
) -> None:
    processed = 0
    by_id = {item.attempt_id: item for item in preview.attempts}
    while processed < request.max_attempts:
        current = _full_preview(store, artifacts, request)
        if (
            current.proposal_digest != preview.proposal_digest
            or current.input_digest != preview.input_digest
            or current.base_revision != preview.base_revision
        ):
            _mark_conflict(store, job_id, writer_token, "source_changed")
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate source changed; create a new proposal",
            )
        with store.begin_immediate() as conn:
            _require_writer(conn, job_id, writer_token)
            pending = conn.execute(
                """
                SELECT attempt_id FROM scheduler_usage_recalculate_items
                WHERE job_id = ? AND status = 'pending'
                ORDER BY ordinal
                LIMIT ?
                """,
                (job_id, request.batch_size),
            ).fetchall()
            missing_candidate = False
            if not pending:
                conflicted = conn.execute(
                    """
                    SELECT COUNT(*) FROM scheduler_usage_recalculate_items
                    WHERE job_id = ? AND status = 'conflict'
                    """,
                    (job_id,),
                ).fetchone()[0]
                if int(conflicted):
                    missing_candidate = True
                else:
                    return
            for index, row in enumerate(pending):
                if processed >= request.max_attempts:
                    break
                item = by_id.get(str(row["attempt_id"]))
                if item is None:
                    missing_candidate = True
                    break
                conn.execute(
                    """
                    UPDATE scheduler_usage_recalculate_items
                    SET status = 'candidate', candidate_payload = ?, diagnostic_codes = ?
                    WHERE job_id = ? AND attempt_id = ?
                    """,
                    (
                        canonical_json(_candidate_payload(item)),
                        canonical_json(list(item.diagnostics)),
                        job_id,
                        item.attempt_id,
                    ),
                )
                processed += 1
                if index + 1 < len(pending):
                    _maybe_barrier(store, "between_attempts")
            high_water = conn.execute(
                """
                SELECT COUNT(*) FROM scheduler_usage_recalculate_items
                WHERE job_id = ? AND status = 'candidate'
                """,
                (job_id,),
            ).fetchone()[0]
            conn.execute(
                """
                UPDATE scheduler_usage_recalculate_jobs
                SET high_water = ?, updated_at = ?
                WHERE job_id = ? AND writer_token = ?
                """,
                (
                    int(high_water),
                    encode_utc_instant(datetime.now(tz=UTC)),
                    job_id,
                    writer_token,
                ),
            )
            _maybe_barrier(store, "before_batch_commit")
        if missing_candidate:
            _mark_conflict(store, job_id, writer_token, "candidate_invalid")
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate candidate is missing from the proposal",
            )
        _maybe_barrier(store, "after_batch_commit")
        if processed >= request.max_attempts:
            remaining = _pending_count(store, job_id)
            if remaining:
                _stop_job(store, job_id, writer_token)
                return
    remaining = _pending_count(store, job_id)
    if remaining:
        _stop_job(store, job_id, writer_token)


def _publish_job(
    store: SqliteSchedulerStore,
    artifacts: ReadOnlyProtectedArtifactStore,
    request: UsageRecalculateRequest,
    job_id: str,
    preview: RecalculateReceipt,
    moment: datetime,
    writer_token: str,
) -> PublicationReceipt:
    try:
        with store.begin_read() as conn:
            job = _job_row(conn, job_id)
            if str(job["status"]) == "completed":
                receipt_row = conn.execute(
                    """
                    SELECT * FROM scheduler_usage_publication_receipts
                    WHERE job_id = ? AND action = 'publish'
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (job_id,),
                ).fetchone()
                return _frozen_transition_receipt(
                    conn,
                    job=job,
                    receipt=receipt_row,
                    mode=cast(Literal["apply", "resume"], request.mode),
                )
            conflicted = conn.execute(
                """
                SELECT COUNT(*) FROM scheduler_usage_recalculate_items
                WHERE job_id = ? AND status = 'conflict'
                """,
                (job_id,),
            ).fetchone()[0]
            if int(conflicted):
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CONFLICT,
                    "usage recalculate candidate content does not match the approved proposal",
                )
            pending = conn.execute(
                """
                SELECT COUNT(*) FROM scheduler_usage_recalculate_items
                WHERE job_id = ? AND status = 'pending'
                """,
                (job_id,),
            ).fetchone()[0]
            if int(pending):
                _stop_job(store, job_id, writer_token)
                job = _job_row_store(store, job_id)
                return _job_receipt(job, preview, published=False, diagnostics=("incomplete_job",))
            if not _job_matches_preview(job, preview, request):
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.CONFLICT,
                    "usage recalculate publication is stale",
                )
            authenticate_publication_selection(conn)
            _verify_candidates(conn, job, preview)
            _verify_incoming_publication(conn, preview)
        _maybe_barrier(store, "after_candidate_verify")
        current = _full_preview(store, artifacts, request)
        _require_publishable(current, preview.proposal_digest)
        if (
            current.input_digest != preview.input_digest
            or current.base_revision != preview.base_revision
            or current.summary.corrected_known_total != preview.summary.corrected_known_total
            or current.summary.original_known_total != preview.summary.original_known_total
        ):
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate publication is stale",
            )
    except UsageRecalculateBarrier:
        raise
    except SchedulerEngineError as exc:
        if exc.kind in {
            SchedulerEngineErrorKind.CONFLICT,
            SchedulerEngineErrorKind.CORRUPTION,
            SchedulerEngineErrorKind.VALIDATION,
        }:
            _mark_conflict(store, job_id, writer_token, _conflict_code(exc))
        raise
    except (json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
        _mark_conflict(store, job_id, writer_token, "candidate_invalid")
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate candidate content does not match the approved proposal",
        ) from exc
    _maybe_barrier(store, "before_activate")
    now_text = encode_utc_instant(moment)
    try:
        receipt = _activate_publication(
            store,
            artifacts,
            request,
            job_id,
            preview,
            writer_token,
            now_text,
        )
    except SchedulerEngineError as exc:
        if exc.kind in {
            SchedulerEngineErrorKind.CONFLICT,
            SchedulerEngineErrorKind.CORRUPTION,
            SchedulerEngineErrorKind.VALIDATION,
        }:
            _mark_conflict(store, job_id, writer_token, _conflict_code(exc))
        raise
    if receipt is None:
        _mark_conflict(store, job_id, writer_token, "publication_stale")
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate publication lost the concurrent comparison",
        )
    _maybe_barrier(store, "after_activate_before_receipt")
    _checkpoint_write(store.db_path)
    return receipt


def _activate_publication(
    store: SqliteSchedulerStore,
    artifacts: ReadOnlyProtectedArtifactStore,
    request: UsageRecalculateRequest,
    job_id: str,
    preview: RecalculateReceipt,
    writer_token: str,
    now_text: str,
) -> PublicationReceipt | None:
    concurrent_lost = False
    receipt: PublicationReceipt | None = None
    with store.begin_immediate() as conn:
        _require_writer(conn, job_id, writer_token)
        job = _job_row(conn, job_id)
        try:
            _verify_candidates(conn, job, preview)
        except (SchedulerEngineError, json.JSONDecodeError, ValueError, TypeError, KeyError):
            concurrent_lost = True
        try:
            concurrent = _full_preview_locked(store, conn, artifacts, request)
        except (SchedulerEngineError, OSError, sqlite3.Error, ValueError, TypeError, KeyError):
            concurrent_lost = True
            concurrent = preview
        if not concurrent_lost:
            try:
                _verify_candidates(conn, job, concurrent)
            except (SchedulerEngineError, json.JSONDecodeError, ValueError, TypeError, KeyError):
                concurrent_lost = True
        active = _active_row(conn)
        selection = None if active["revision_id"] is None else str(active["revision_id"])
        try:
            authenticate_publication_selection(conn)
            _verify_incoming_publication(conn, preview)
        except SchedulerEngineError:
            concurrent_lost = True
        if (
            concurrent.proposal_digest != preview.proposal_digest
            or concurrent.input_digest != preview.input_digest
            or concurrent.base_revision != preview.base_revision
            or not concurrent.fit_to_publish
            or concurrent.summary.conflict > 0
            or not _job_matches_preview(job, preview, request)
            or str(job["base_revision"]) != preview.base_revision
            or int(job["selection_generation"]) != int(active["generation"])
            or _optional_text(job["selection_revision"]) != selection
        ):
            concurrent_lost = True
        if not concurrent_lost:
            approved = {item.attempt_id: item for item in preview.attempts}
            current_items = {item.attempt_id: item for item in concurrent.attempts}
            if set(approved) != set(current_items) or any(
                _candidate_payload(approved[attempt_id])
                != _candidate_payload(current_items[attempt_id])
                for attempt_id in approved
            ):
                concurrent_lost = True
        records: list[dict[str, object]] = []
        digest = attempt_set_digest(preview.attempts, preview.algorithm_version)
        previous = selection
        revision_id = ""
        if not concurrent_lost:
            for item in preview.attempts:
                records.append(_publication_item_record(item))
            membership = publication_membership_digest(records)
            version_payload = {
                "original_known_total": preview.summary.original_known_total,
                "corrected_known_total": preview.summary.corrected_known_total,
                "attempts": len(preview.attempts),
                "membership_digest": membership,
            }
            revision_id = revision_digest(
                proposal_digest=preview.proposal_digest,
                input_digest=preview.input_digest,
                base_revision=preview.base_revision,
                attempt_set=digest,
                previous_revision_id=previous or HISTORICAL_REVISION,
                membership_digest=membership,
                payload_digest=canonical_sha256(version_payload),
                algorithm_version=preview.algorithm_version,
            )
            existing_version = conn.execute(
                "SELECT revision_id FROM scheduler_usage_publication_versions WHERE revision_id = ?",
                (revision_id,),
            ).fetchone()
            if existing_version is None:
                conn.execute(
                    """
                    INSERT INTO scheduler_usage_publication_versions(
                        revision_id, algorithm_version, proposal_digest, input_digest,
                        base_revision, attempt_set_digest, previous_revision_id, payload,
                        created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        revision_id,
                        preview.algorithm_version,
                        preview.proposal_digest,
                        preview.input_digest,
                        preview.base_revision,
                        digest,
                        previous or HISTORICAL_REVISION,
                        canonical_json(version_payload),
                        now_text,
                    ),
                )
                for record in records:
                    conn.execute(
                        """
                        INSERT INTO scheduler_usage_publication_items(
                            revision_id, attempt_id, run_id, provider, role, stage,
                            classification, coverage, contribution_payload, original_payload,
                            contribution_sha256, original_sha256, diagnostics, session_key,
                            previous_attempt_id, configured_model, inference
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            revision_id,
                            record["attempt_id"],
                            record["run_id"],
                            record["provider"],
                            record["role"],
                            record["stage"],
                            record["classification"],
                            record["coverage"],
                            record["contribution_payload"],
                            record["original_payload"],
                            payload_text_sha256(record["contribution_payload"]),
                            payload_text_sha256(record["original_payload"]) or "",
                            record["diagnostics"],
                            record["session_key"],
                            record["previous_attempt_id"],
                            record["configured_model"],
                            record["inference"],
                        ),
                    )
            load_publication_revision(conn, revision_id)
            next_generation = int(active["generation"]) + 1
            conn.execute(
                """
                UPDATE scheduler_usage_publication_active
                SET revision_id = ?, previous_revision_id = ?, generation = ?, updated_at = ?
                WHERE scope = 'all'
                """,
                (revision_id, previous, next_generation, now_text),
            )
            conn.execute(
                """
                UPDATE scheduler_usage_recalculate_jobs
                SET status = 'completed', writer_token = NULL, writer_pid = NULL, updated_at = ?
                WHERE job_id = ? AND writer_token = ?
                """,
                (now_text, job_id, writer_token),
            )
            receipt = PublicationReceipt(
                mode=cast(Literal["apply", "resume"], request.mode),
                algorithm_version=preview.algorithm_version,
                job_id=job_id,
                job_status="completed",
                revision_id=revision_id,
                previous_revision_id=previous or HISTORICAL_REVISION,
                proposal_digest=preview.proposal_digest,
                input_digest=preview.input_digest,
                base_revision=preview.base_revision,
                attempt_set_digest=digest,
                published=True,
                original_known_total=preview.summary.original_known_total,
                corrected_known_total=preview.summary.corrected_known_total,
                fit_to_publish=True,
                inventory_complete=True,
            )
            _insert_receipt(
                conn,
                receipt,
                action="publish",
                job_id=job_id,
                generation=next_generation,
                now_text=now_text,
            )
    if concurrent_lost:
        return None
    return receipt


def _publication_item_record(item: RecalculateAttempt) -> dict[str, object]:
    try:
        built = contribution_from_attempt(item)
    except ValueError as exc:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate candidate counters are invalid",
        ) from exc
    return {
        "attempt_id": item.attempt_id,
        "run_id": item.run_id,
        "provider": item.provider,
        "role": item.role,
        "stage": item.stage,
        "classification": item.classification,
        "coverage": publication_coverage(item.classification),
        "contribution_payload": None if built is None else built.model_dump_json(),
        "original_payload": canonical_json(item.original.model_dump(mode="json")),
        "diagnostics": canonical_json(list(item.diagnostics)),
        "session_key": item.session_key,
        "previous_attempt_id": item.previous_attempt_id,
        "configured_model": item.configured_model,
        "inference": 1 if item.inference else 0,
    }


def _full_preview_locked(
    store: SqliteSchedulerStore,
    conn: sqlite3.Connection,
    artifacts: ReadOnlyProtectedArtifactStore,
    request: UsageRecalculateRequest,
) -> RecalculateReceipt:
    from ai_dev_loop.scheduler.application.usage_recalculate import _evaluate

    evaluation = UsageRecalculateRequest(
        mode="check",
        scope="all",
        batch_size=request.max_attempts,
        offset=0,
        max_attempts=request.max_attempts,
        include_codex_rollouts=request.include_codex_rollouts,
    )
    return _evaluate(store, conn, artifacts, evaluation)


def _candidate_payload(item: RecalculateAttempt) -> dict[str, object]:
    return {
        "attempt_id": item.attempt_id,
        "run_id": item.run_id,
        "provider": item.provider,
        "role": item.role,
        "stage": item.stage,
        "configured_model": item.configured_model,
        "classification": item.classification,
        "coverage": publication_coverage(item.classification),
        "corrected": item.corrected.model_dump(mode="json"),
        "original": item.original.model_dump(mode="json"),
        "native": None
        if item.corrected_native is None
        else item.corrected_native.model_dump(mode="json"),
        "normalized": None
        if item.corrected_normalized is None
        else item.corrected_normalized.model_dump(mode="json"),
        "diagnostics": list(item.diagnostics),
        "session_key": item.session_key,
        "previous_attempt_id": item.previous_attempt_id,
        "inference": item.inference,
    }


def _verify_incoming_publication(conn: sqlite3.Connection, preview: RecalculateReceipt) -> None:
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "scheduler_codex_usage_identities" not in tables:
        return
    for item in preview.attempts:
        if item.session_key is None:
            continue
        identity = conn.execute(
            """
            SELECT session_key FROM scheduler_codex_usage_identities
            WHERE attempt_id = ?
            """,
            (item.attempt_id,),
        ).fetchone()
        if identity is not None and str(identity[0]) != item.session_key:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate session evidence contradicts the approved proposal",
            )


def _require_interrupted_apply_bounds(
    store: SqliteSchedulerStore, request: UsageRecalculateRequest
) -> None:
    expected = request.expected_digest
    if expected is None:
        return
    with store.begin_read() as conn:
        row = conn.execute(
            """
            SELECT batch_size, max_attempts
            FROM scheduler_usage_recalculate_jobs
            WHERE status IN ('running', 'stopped')
              AND (expected_digest = ? OR proposal_digest = ?)
            ORDER BY created_at DESC LIMIT 1
            """,
            (expected, expected),
        ).fetchone()
    if row is None:
        return
    if int(row["batch_size"]) != request.batch_size or int(row["max_attempts"]) != (
        request.max_attempts
    ):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate repeated apply bounds do not match the job",
        )


def _require_completed_job_for_publish_receipt(conn: sqlite3.Connection, job: sqlite3.Row) -> None:
    receipt = conn.execute(
        """
        SELECT 1 FROM scheduler_usage_publication_receipts
        WHERE job_id = ? AND action = 'publish'
        LIMIT 1
        """,
        (str(job["job_id"]),),
    ).fetchone()
    if receipt is not None and str(job["status"]) != "completed":
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is invalid",
        )


@lru_cache(maxsize=1)
def _publication_receipt_validator() -> jsonschema.Draft202012Validator:
    schema = json.loads(
        schema_path("scheduler-usage-publication-receipt-v1.json").read_text(encoding="utf-8")
    )
    return jsonschema.Draft202012Validator(schema)


def _validate_stored_receipt(payload: dict[str, object]) -> PublicationReceipt:
    try:
        _publication_receipt_validator().validate(payload)
        typed = dict(payload)
        diagnostics = typed.get("diagnostics")
        if isinstance(diagnostics, list):
            typed["diagnostics"] = tuple(diagnostics)
        return PublicationReceipt.model_validate(typed)
    except (
        jsonschema.ValidationError,
        PydanticValidationError,
        TypeError,
        ValueError,
        KeyError,
    ) as exc:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt is invalid",
        ) from exc


def _conflict_interrupted_approval(database: Path, expected_digest: str) -> None:
    readonly = SqliteSchedulerStore.open_readonly(database)
    with readonly.begin_read() as conn:
        pending = conn.execute(
            """
            SELECT 1 FROM scheduler_usage_recalculate_jobs
            WHERE status IN ('running', 'stopped')
              AND (expected_digest = ? OR proposal_digest = ?)
            LIMIT 1
            """,
            (expected_digest, expected_digest),
        ).fetchone()
    if pending is None:
        return
    store = SqliteSchedulerStore(database)
    _checkpoint_write(database)
    with store.begin_immediate() as conn:
        rows = conn.execute(
            """
            SELECT job_id FROM scheduler_usage_recalculate_jobs
            WHERE status IN ('running', 'stopped')
              AND (expected_digest = ? OR proposal_digest = ?)
            ORDER BY created_at
            """,
            (expected_digest, expected_digest),
        ).fetchall()
        for row in rows:
            job_id = str(row["job_id"])
            token = _claim_writer(conn, job_id)
            updated = conn.execute(
                """
                UPDATE scheduler_usage_recalculate_jobs
                SET status = 'conflict', diagnostic_codes = ?, writer_token = NULL,
                    writer_pid = NULL, updated_at = ?
                WHERE job_id = ? AND writer_token = ? AND status IN ('running', 'stopped')
                """,
                (
                    canonical_json(["source_changed"]),
                    encode_utc_instant(datetime.now(tz=UTC)),
                    job_id,
                    token,
                ),
            )
            if updated.rowcount != 1:
                raise SchedulerEngineError(
                    SchedulerEngineErrorKind.BUSY,
                    "usage recalculate job already has a writer",
                )


def _verify_candidates(
    conn: sqlite3.Connection, job: sqlite3.Row, preview: RecalculateReceipt
) -> None:
    rows = conn.execute(
        """
        SELECT * FROM scheduler_usage_recalculate_items
        WHERE job_id = ?
        ORDER BY ordinal
        """,
        (str(job["job_id"]),),
    ).fetchall()
    if len(rows) != int(job["snapshot_count"]) or len(rows) != len(preview.attempts):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate candidate membership does not match the proposal",
        )
    if int(job["high_water"]) != int(job["snapshot_count"]):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate candidate checkpoint does not match the proposal",
        )
    expected = {item.attempt_id: item for item in preview.attempts}
    if {str(row["attempt_id"]) for row in rows} != set(expected):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate candidate membership does not match the proposal",
        )
    for row in rows:
        if str(row["status"]) != "candidate" or row["candidate_payload"] is None:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate candidate content is incomplete",
            )
        item = expected[str(row["attempt_id"])]
        payload = json.loads(str(row["candidate_payload"]))
        if payload != _candidate_payload(item) or str(row["run_id"]) != item.run_id:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage recalculate candidate content does not match the approved proposal",
            )


def _claim_writer(conn: sqlite3.Connection, job_id: str) -> str:
    job = _job_row(conn, job_id)
    if str(job["status"]) not in {"running", "stopped"}:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate resume requires a new proposal",
        )
    pid = job["writer_pid"]
    if pid is not None and _pid_alive(int(pid)):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.BUSY,
            "usage recalculate job already has a writer",
        )
    claimed = uuid.uuid4().hex
    updated = conn.execute(
        """
        UPDATE scheduler_usage_recalculate_jobs
        SET writer_token = ?, writer_pid = ?, status = 'running'
        WHERE job_id = ? AND status IN ('running', 'stopped')
        """,
        (claimed, os.getpid(), job_id),
    )
    if updated.rowcount != 1:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.BUSY,
            "usage recalculate job already has a writer",
        )
    return claimed


def _require_writer(conn: sqlite3.Connection, job_id: str, writer_token: str) -> None:
    job = _job_row(conn, job_id)
    if job["writer_token"] != writer_token:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.BUSY,
            "usage recalculate job already has a writer",
        )


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _dependent_descendants(conn: sqlite3.Connection, revision_id: str) -> bool:
    published = conn.execute(
        """
        SELECT 1 FROM scheduler_usage_publication_items
        WHERE revision_id = ?
        LIMIT 1
        """,
        (revision_id,),
    ).fetchone()
    if published is None:
        return False
    tables = {
        str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    if "scheduler_codex_usage_identities" in tables:
        identity_descendant = conn.execute(
            """
            SELECT 1
            FROM scheduler_usage_publication_items AS published
            JOIN scheduler_codex_usage_identities AS later
              ON later.session_key = published.session_key
            WHERE published.revision_id = ?
              AND published.session_key IS NOT NULL
              AND NOT EXISTS (
                    SELECT 1 FROM scheduler_usage_publication_items AS owned
                    WHERE owned.revision_id = published.revision_id
                      AND owned.attempt_id = later.attempt_id
              )
            LIMIT 1
            """,
            (revision_id,),
        ).fetchone()
        if identity_descendant is not None:
            return True
        identity_session_descendant = conn.execute(
            """
            SELECT 1
            FROM scheduler_usage_publication_items AS published
            JOIN scheduler_codex_usage_identities AS published_identity
              ON published_identity.attempt_id = published.attempt_id
            JOIN scheduler_codex_usage_identities AS later
              ON later.session_key = published_identity.session_key
            WHERE published.revision_id = ?
              AND NOT EXISTS (
                    SELECT 1 FROM scheduler_usage_publication_items AS owned
                    WHERE owned.revision_id = published.revision_id
                      AND owned.attempt_id = later.attempt_id
              )
            LIMIT 1
            """,
            (revision_id,),
        ).fetchone()
        if identity_session_descendant is not None:
            return True
    if "scheduler_codex_usage_boundaries" in tables:
        boundary_descendant = conn.execute(
            """
            SELECT 1
            FROM scheduler_codex_usage_boundaries AS later
            WHERE later.previous_attempt_id IN (
                SELECT attempt_id FROM scheduler_usage_publication_items
                WHERE revision_id = ?
            )
              AND NOT EXISTS (
                    SELECT 1 FROM scheduler_usage_publication_items AS owned
                    WHERE owned.revision_id = ?
                      AND owned.attempt_id = later.attempt_id
              )
            LIMIT 1
            """,
            (revision_id, revision_id),
        ).fetchone()
        if boundary_descendant is not None:
            return True
    later_previous = conn.execute(
        """
        SELECT 1
        FROM scheduler_usage_publication_items AS later
        WHERE later.previous_attempt_id IN (
            SELECT attempt_id FROM scheduler_usage_publication_items
            WHERE revision_id = ?
        )
          AND NOT EXISTS (
                SELECT 1 FROM scheduler_usage_publication_items AS owned
                WHERE owned.revision_id = ?
                  AND owned.attempt_id = later.attempt_id
          )
        LIMIT 1
        """,
        (revision_id, revision_id),
    ).fetchone()
    return later_previous is not None


def _optional_total(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication receipt totals are invalid",
        )
    return value


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    return str(value)


def _same_revision(left: str | None, right: str | None) -> bool:
    normalized_left = None if left in {None, HISTORICAL_REVISION} else left
    normalized_right = None if right in {None, HISTORICAL_REVISION} else right
    return normalized_left == normalized_right


def _checkpoint_write(database: Path) -> None:
    physical = database.resolve()
    with sqlite3.connect(physical) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _active_row(conn: sqlite3.Connection) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM scheduler_usage_publication_active WHERE scope = 'all'"
    ).fetchone()
    if row is None:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CORRUPTION,
            "usage publication selection is missing",
        )
    return cast(sqlite3.Row, row)


def _job_row(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if row is None:
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.NOT_FOUND,
            "usage recalculate job not found",
        )
    return cast(sqlite3.Row, row)


def _job_row_store(store: SqliteSchedulerStore, job_id: str) -> sqlite3.Row:
    with store.begin_read() as conn:
        return _job_row(conn, job_id)


def _pending_count(store: SqliteSchedulerStore, job_id: str) -> int:
    with store.begin_read() as conn:
        return int(
            conn.execute(
                """
                SELECT COUNT(*) FROM scheduler_usage_recalculate_items
                WHERE job_id = ? AND status = 'pending'
                """,
                (job_id,),
            ).fetchone()[0]
        )


def _stop_job(store: SqliteSchedulerStore, job_id: str, writer_token: str) -> None:
    with store.begin_immediate() as conn:
        _require_writer(conn, job_id, writer_token)
        conn.execute(
            """
            UPDATE scheduler_usage_recalculate_jobs
            SET status = 'stopped', writer_token = NULL, writer_pid = NULL, updated_at = ?
            WHERE job_id = ? AND writer_token = ?
            """,
            (encode_utc_instant(datetime.now(tz=UTC)), job_id, writer_token),
        )


def _release_writer(store: SqliteSchedulerStore, job_id: str, writer_token: str) -> None:
    with store.begin_immediate() as conn:
        conn.execute(
            """
            UPDATE scheduler_usage_recalculate_jobs
            SET writer_token = NULL, writer_pid = NULL, updated_at = ?
            WHERE job_id = ? AND writer_token = ? AND status IN ('running', 'stopped')
            """,
            (encode_utc_instant(datetime.now(tz=UTC)), job_id, writer_token),
        )


def _mark_conflict(store: SqliteSchedulerStore, job_id: str, writer_token: str, code: str) -> None:
    with store.begin_immediate() as conn:
        _require_writer(conn, job_id, writer_token)
        updated = conn.execute(
            """
            UPDATE scheduler_usage_recalculate_jobs
            SET status = 'conflict', diagnostic_codes = ?, writer_token = NULL,
                writer_pid = NULL, updated_at = ?
            WHERE job_id = ? AND writer_token = ? AND status IN ('running', 'stopped')
            """,
            (
                canonical_json([code]),
                encode_utc_instant(datetime.now(tz=UTC)),
                job_id,
                writer_token,
            ),
        )
        if updated.rowcount != 1:
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.BUSY,
                "usage recalculate job already has a writer",
            )


def _conflict_code(exc: SchedulerEngineError) -> str:
    message = str(exc)
    if "candidate" in message:
        return "candidate_invalid"
    if "digest" in message or "source" in message or "proposal" in message:
        return "source_changed"
    if "selection" in message:
        return "selection_changed"
    return "publication_stale"


def _job_receipt(
    job: sqlite3.Row,
    preview: RecalculateReceipt,
    *,
    published: bool,
    diagnostics: tuple[str, ...],
) -> PublicationReceipt:
    return PublicationReceipt(
        mode="apply",
        algorithm_version=preview.algorithm_version,
        job_id=str(job["job_id"]),
        job_status=cast(Literal["running", "completed", "stopped", "conflict"], str(job["status"])),
        proposal_digest=preview.proposal_digest,
        input_digest=preview.input_digest,
        base_revision=preview.base_revision,
        attempt_set_digest=str(job["attempt_set_digest"]),
        published=published,
        diagnostics=diagnostics,
        original_known_total=preview.summary.original_known_total,
        corrected_known_total=preview.summary.corrected_known_total,
        fit_to_publish=preview.fit_to_publish,
        inventory_complete=preview.inventory_complete,
    )


def _insert_receipt(
    conn: sqlite3.Connection,
    receipt: PublicationReceipt,
    *,
    action: Literal["publish", "revert"],
    job_id: str | None,
    generation: int,
    now_text: str,
) -> None:
    payload = receipt.model_dump(mode="json")
    receipt_id = receipt_digest(
        action=action,
        source_revision_id=receipt.previous_revision_id,
        destination_revision_id=receipt.revision_id,
        proposal_digest=receipt.proposal_digest,
        job_id=job_id,
        generation=generation,
    )
    existing = conn.execute(
        """
        SELECT action, revision_id, previous_revision_id, proposal_digest, job_id, payload
        FROM scheduler_usage_publication_receipts
        WHERE receipt_id = ?
        """,
        (receipt_id,),
    ).fetchone()
    encoded = canonical_json(payload)
    if existing is not None:
        if (
            str(existing["action"]) != action
            or _optional_text(existing["revision_id"]) != receipt.revision_id
            or _optional_text(existing["previous_revision_id"]) != receipt.previous_revision_id
            or str(existing["proposal_digest"]) != receipt.proposal_digest
            or _optional_text(existing["job_id"]) != job_id
            or str(existing["payload"]) != encoded
        ):
            raise SchedulerEngineError(
                SchedulerEngineErrorKind.CONFLICT,
                "usage publication receipt identity conflict",
            )
        return
    conn.execute(
        """
        INSERT INTO scheduler_usage_publication_receipts(
            receipt_id, action, revision_id, previous_revision_id, proposal_digest,
            job_id, generation, payload, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            receipt_id,
            action,
            receipt.revision_id,
            receipt.previous_revision_id,
            receipt.proposal_digest,
            job_id,
            generation,
            encoded,
            now_text,
        ),
    )


def _require_resume_bounds(job: sqlite3.Row, request: UsageRecalculateRequest) -> None:
    if int(job["batch_size"]) != request.batch_size or int(job["max_attempts"]) != (
        request.max_attempts
    ):
        raise SchedulerEngineError(
            SchedulerEngineErrorKind.CONFLICT,
            "usage recalculate resume bounds do not match the job",
        )


def _maybe_barrier(store: SqliteSchedulerStore, name: str) -> None:
    if store.usage_recalculate_barrier == name:
        store.usage_recalculate_barrier = None
        raise UsageRecalculateBarrier(name)
