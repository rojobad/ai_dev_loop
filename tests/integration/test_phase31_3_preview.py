"""H-01..04 production preview against isolated scheduler fixtures."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from tests.conftest import FIXTURE_REPO
from tests.integration.test_phase25_3_sdk_recovery import _submit_sdk_run, _tick_until_kind
from tests.integration.test_phase25_6_sdk_busy import (
    test_abort_after_pre_send_interruption_sends_nothing as run_abort_pre_send,
)
from tests.integration.test_phase25_6_sdk_busy import (
    test_missing_creation_proof_or_unproven_busy_keeps_the_reservation as run_missing_proof,
)
from tests.integration.test_phase25_6_sdk_busy import (
    test_resolved_pre_send_interruption_sends_one_initial_prompt as run_resolved_pre_send,
)
from tests.integration.test_phase25_6_sdk_busy import (
    test_unknown_creation_status_holds_without_cancellation as run_unknown_creation,
)
from tests.integration.test_phase30_1_usage_ingestion import (
    _CORRECTION_USAGE,
    _IMPLEMENTER_USAGE,
    _REVIEW_USAGE,
    _complete_codex,
    _drop_one_bound_observation,
    _restart_tick,
)
from tests.integration.test_phase30_1_usage_ingestion import scheduler_paths as scheduler_paths
from tests.integration.test_phase30_1_usage_ingestion import (
    test_s02_codex_initial_and_review_persist_exact_counters_once as run_s02_codex_counters,
)
from tests.integration.test_phase30_1_usage_ingestion import (
    test_s02_multiple_codex_turns_are_one_attempt as run_s02_multiple_codex_turns,
)
from tests.integration.test_phase30_3_database_only_restore import _drive_until_blocked
from tests.integration.test_phase31_2_failures import (
    _sdk,
    _with_rollouts,
)
from tests.integration.test_phase31_2_failures import (
    test_f01_f02_failure_and_successor as run_f01_f02_failure_and_successor,
)
from tests.integration.test_phase31_2_failures import (
    test_f03_f04_sdk_replay as run_f03_f04_sdk_replay,
)
from tests.integration.test_phase31_2_failures import (
    test_f04_killed_sdk_stream as run_f04_killed_sdk_stream,
)
from tests.integration.test_phase31_2_failures import (
    test_f04_stopped_worker_restart as run_f04_stopped_worker_restart,
)
from tests.integration.test_phase31_2_failures import (
    test_r01_r14_r19_endpoints as run_r01_r14_r19_endpoints,
)
from tests.integration.test_phase31_2_failures import (
    test_r01_stdout_gap as run_r01_stdout_gap,
)
from tests.integration.test_phase31_2_failures import (
    test_r09_r13_mixed_publications as run_r09_r13_mixed_publications,
)
from tests.integration.test_phase31_2_failures import (
    test_r12_r13_publications as run_r12_r13_publications,
)
from tests.integration.test_phase31_2_failures import (
    test_r13_active_abort as run_r13_active_abort,
)
from tests.integration.test_phase31_2_failures import (
    test_r13_active_abort_checkpoint as run_r13_active_abort_checkpoint,
)
from tests.integration.test_phase31_2_failures import (
    test_r17_equal_terminal_types as run_r17_equal_terminal_types,
)
from tests.integration.test_phase31_2_failures import (
    test_r17_first_total as run_r17_first_total,
)
from tests.integration.test_phase31_2_failures import (
    test_r17_r18_recovered_diagnostics as run_r17_r18_recovered_diagnostics,
)
from tests.integration.test_phase31_2_failures import (
    test_r17_sanitized_terminal as run_r17_sanitized_terminal,
)
from tests.integration.test_phase31_2_failures import (
    test_r18_r21_r23_first_replay as run_r18_r21_r23_first_replay,
)
from tests.integration.test_phase31_2_failures import (
    test_r18_r22_r24_sdk_events as run_r18_r22_r24_sdk_events,
)
from tests.integration.test_phase31_2_failures import (
    test_r26_rebuild_revisions as run_r26_rebuild_revisions,
)
from tests.integration.test_phase31_2_failures import (
    test_r27_independent_offsets as run_r27_independent_offsets,
)
from tests.integration.test_phase31_2_failures import (
    test_r28_sanitized_stream_rejection as run_r28_sanitized_stream_rejection,
)
from tests.integration.test_phase31_2_failures import (
    test_r28_valid_stream_controls as run_r28_valid_stream_controls,
)
from tests.unit.scheduler.test_phase27_2_codex_implementer import _run_until, _submit, _tick
from tests.unit.scheduler.test_phase27_2_implementer_capacity import (
    test_proven_no_session_quota_gets_one_bootstrap_retry as run_quota_retry,
)
from typer.testing import CliRunner

from ai_dev_loop.cli import app
from ai_dev_loop.integration_api.process_output_auth import authenticate_process_attempt
from ai_dev_loop.scheduler.application.attempt_backend import TerminationClass
from ai_dev_loop.scheduler.application.attempt_envelope import (
    build_result_envelope,
    envelope_sha256,
    parse_result_envelope,
)
from ai_dev_loop.scheduler.application.contracts import SchedulerEngineError
from ai_dev_loop.scheduler.application.fake_attempt_backend import (
    FakeAgentProcessBackend,
    FakeAttemptScenario,
)
from ai_dev_loop.scheduler.application.implementer_timeout_retry import ImplementerRetryService
from ai_dev_loop.scheduler.application.start import start_run
from ai_dev_loop.scheduler.application.submission import SubmitOptions, submit_run
from ai_dev_loop.scheduler.application.token_usage_capture import MAX_USAGE_OBSERVATION_BYTES
from ai_dev_loop.scheduler.application.token_usage_query import scheduler_usage
from ai_dev_loop.scheduler.application.usage_backfill import (
    parse_usage_backfill_request,
    run_usage_backfill,
)
from ai_dev_loop.scheduler.application.usage_ingestion import settle_ingested_attempt_usage
from ai_dev_loop.scheduler.application.usage_recalculate import (
    parse_usage_recalculate_request,
    run_usage_recalculate,
)
from ai_dev_loop.scheduler.domain.codex_usage import CodexRevision
from ai_dev_loop.scheduler.domain.common import payload_sha256
from ai_dev_loop.scheduler.domain.cursor_contract import (
    MAX_CURSOR_EVENTS_ARTIFACT_BYTES,
    cursor_sdk_attempt_journal_rel,
    cursor_sdk_attempt_metadata_rel,
)
from ai_dev_loop.scheduler.domain.usage_facts import UsageFactPayloadV1, canonical_sha256
from ai_dev_loop.scheduler.infrastructure.paths import run_artifact_root
from ai_dev_loop.scheduler.infrastructure.readonly_protected_artifacts import (
    ReadOnlyProtectedArtifactStore,
)
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore
from ai_dev_loop.state import utc_now

runner = CliRunner()
A = [
    {
        "input_tokens": 80,
        "output_tokens": 20,
        "cached_input_tokens": 10,
        "total_tokens": 100,
    }
]
B = [{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]
CUMULATIVE = [
    {
        "input_tokens": 80,
        "output_tokens": 20,
        "cached_input_tokens": 10,
        "total_tokens": 100,
    },
    {
        "input_tokens": 125,
        "output_tokens": 35,
        "cached_input_tokens": 20,
        "total_tokens": 160,
    },
    {
        "input_tokens": 161,
        "output_tokens": 49,
        "cached_input_tokens": 30,
        "total_tokens": 210,
    },
]


def _snapshot(root: Path) -> dict[str, object]:
    files = []
    if root.exists():
        for path in sorted(root.rglob("*")):
            files.append(
                (
                    str(path.relative_to(root)),
                    path.stat().st_mode,
                    hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir",
                )
            )
    return {"files": files}


def _checkpoint(database: Path) -> None:
    with sqlite3.connect(database) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _downgrade_to_schema_22(database: Path) -> None:
    with sqlite3.connect(database) as conn:
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_publication_receipts")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_recalculate_items")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_recalculate_jobs")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_publication_active")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_publication_items")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_publication_versions")
        conn.execute("DROP TABLE IF EXISTS scheduler_codex_usage_active")
        conn.execute("DROP TABLE IF EXISTS scheduler_codex_usage_revisions")
        conn.execute("DROP TABLE IF EXISTS scheduler_codex_usage_boundaries")
        conn.execute("DROP TABLE IF EXISTS scheduler_codex_usage_identities")
        conn.execute("DROP TABLE IF EXISTS scheduler_codex_usage_legacy")
        conn.execute("DELETE FROM scheduler_schema_migrations WHERE version >= 23")
        conn.execute("PRAGMA user_version = 22")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _attempt_rows(database: Path, run_id: str) -> list[sqlite3.Row]:
    with sqlite3.connect(database) as conn:
        conn.row_factory = sqlite3.Row
        return list(
            conn.execute(
                """
                SELECT attempt.*, effect.effect_kind
                FROM scheduler_attempts AS attempt
                JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
                WHERE attempt.run_id = ?
                ORDER BY attempt.rowid
                """,
                (run_id,),
            )
        )


def _rewrite_stdout(paths: dict[str, Path], row: sqlite3.Row, mutator) -> dict[str, object]:
    run_root = run_artifact_root(paths["artifact_root"], str(row["run_id"]))
    stdout = run_root / str(row["stdout_artifact_path"])
    payload = json.loads(stdout.read_text(encoding="utf-8"))
    mutator(payload)
    stdout.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(stdout, 0o600)
    result = run_root / str(row["result_artifact_path"])
    envelope = parse_result_envelope(result.read_bytes())
    rebuilt = build_result_envelope(
        attempt_id=envelope.attempt_id,
        unit_identity=envelope.unit_identity,
        exit_code=envelope.exit_code,
        termination_class=TerminationClass(envelope.termination_class),
        stdout_artifact_path=envelope.stdout_artifact_path,
        stdout_sha256=hashlib.sha256(stdout.read_bytes()).hexdigest(),
        stderr_artifact_path=envelope.stderr_artifact_path,
        stderr_sha256=envelope.stderr_sha256,
    )
    result.write_bytes(rebuilt)
    os.chmod(result, 0o600)
    digest = envelope_sha256(rebuilt)
    with sqlite3.connect(paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_attempts SET completion_envelope_sha256 = ? WHERE attempt_id = ?",
            (digest, str(row["attempt_id"])),
        )
        tables = {
            str(item[0])
            for item in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "scheduler_usage_attempt_facts" in tables:
            fence = row["completion_fence_id"]
            conn.execute(
                """
                UPDATE scheduler_usage_attempt_facts
                SET binding_kind = 'completion_envelope', binding_sha256 = ?,
                    completion_fence_id = ?
                WHERE logical_attempt_id = ?
                """,
                (digest, fence, str(row["attempt_id"])),
            )
            conn.execute(
                """
                UPDATE scheduler_usage_observations
                SET binding_kind = 'completion_envelope', binding_sha256 = ?,
                    completion_fence_id = ?
                WHERE logical_attempt_id = ?
                """,
                (digest, fence, str(row["attempt_id"])),
            )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return payload


def _preview(paths: dict[str, Path], **overrides: object):
    request = parse_usage_recalculate_request(
        all_runs=True,
        check=True,
        batch_size=int(overrides.get("batch_size", 32)),
        offset=int(overrides.get("offset", 0)),
        max_attempts=int(overrides.get("max_attempts", 100000)),
    )
    return run_usage_recalculate(
        request,
        db_path=paths["db_path"],
        artifact_root=paths["artifact_root"],
    )


def test_h01_preview_is_read_only_and_inventories_runs(
    git_repo, scheduler_paths, monkeypatch, isolated_xdg
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    idle = _submit(git_repo, scheduler_paths, prompt="idle run without attempts")
    _checkpoint(scheduler_paths["db_path"])
    state_root = isolated_xdg / "state" / "ai_dev_loop"
    before = _snapshot(state_root)
    receipt = _preview(scheduler_paths)
    after = _snapshot(state_root)
    assert before == after
    assert receipt.inventory_complete is True
    assert receipt.summary.runs >= 2
    assert receipt.summary.attempts >= 1
    ids = {item.run_id for item in receipt.attempts}
    assert run_id in ids
    assert idle not in ids
    assert idle in receipt.idle_run_ids
    assert receipt.summary.idle_runs >= 1
    classifications = {item.classification for item in receipt.attempts}
    assert "known" in classifications
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    assert version == 24
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        jobs = conn.execute("SELECT COUNT(*) FROM scheduler_usage_recalculate_jobs").fetchone()[0]
    assert jobs == 0


def test_h01_schema_22_and_pre_21_do_not_migrate(isolated_xdg: Path) -> None:
    database = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    database.parent.mkdir(parents=True)
    SqliteSchedulerStore(database)
    with sqlite3.connect(database) as conn:
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_publication_receipts")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_recalculate_items")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_recalculate_jobs")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_publication_active")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_publication_items")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_publication_versions")
        conn.execute("DROP TABLE IF EXISTS scheduler_codex_usage_active")
        conn.execute("DROP TABLE IF EXISTS scheduler_codex_usage_revisions")
        conn.execute("DROP TABLE IF EXISTS scheduler_codex_usage_boundaries")
        conn.execute("DROP TABLE IF EXISTS scheduler_codex_usage_identities")
        conn.execute("DROP TABLE IF EXISTS scheduler_codex_usage_legacy")
        conn.execute("DELETE FROM scheduler_schema_migrations WHERE version >= 23")
        conn.execute("PRAGMA user_version = 22")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = database.read_bytes()
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=database,
        artifact_root=isolated_xdg / "unused-artifacts",
    )
    assert receipt.base_schema_version == 22
    assert database.read_bytes() == before
    with sqlite3.connect(database) as conn:
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_backfill_items")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_backfill_jobs")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_observations")
        conn.execute("DROP TABLE IF EXISTS scheduler_usage_attempt_facts")
        conn.execute("DELETE FROM scheduler_schema_migrations WHERE version >= 21")
        conn.execute("PRAGMA user_version = 20")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = database.read_bytes()
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=database,
        artifact_root=isolated_xdg / "unused-artifacts",
    )
    assert receipt.base_schema_version == 20
    assert "usage_statistics_schema_required" in receipt.diagnostics
    assert receipt.fit_to_publish is False
    assert database.read_bytes() == before
    with sqlite3.connect(database) as conn:
        names = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master")}
    assert "scheduler_usage_attempt_facts" not in names


def test_h02_h03_corrected_codex_deltas_and_source_failures(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(CUMULATIVE[:1]))
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=CUMULATIVE[:1],
        review_usage=B,
        review_sequence="findings,no_findings",
        implementer_sequence="success,success",
    )
    public = scheduler_usage(run_id, **scheduler_paths)
    receipt = _preview(scheduler_paths)
    implementer = [
        item
        for item in receipt.attempts
        if item.run_id == run_id
        and item.role == "implementer"
        and item.classification != "non_inference"
    ]
    assert implementer
    corrected = sum(item.corrected.total_tokens or 0 for item in implementer)
    assert public.direct.known_total_tokens is not None
    assert receipt.summary.corrected_known_total is not None
    copy_root = tmp_path / "copy"
    shutil.copytree(scheduler_paths["db_path"].parent, copy_root)
    copied = _preview(
        {"db_path": copy_root / "engine.sqlite3", "artifact_root": copy_root / "artifacts"}
    )
    assert copied.input_digest == receipt.input_digest
    assert copied.proposal_digest == receipt.proposal_digest
    assert copied.summary.corrected_known_total == receipt.summary.corrected_known_total
    bare = tmp_path / "bare"
    bare.mkdir()
    shutil.copy2(scheduler_paths["db_path"], bare / "engine.sqlite3")
    without_sources = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=bare / "engine.sqlite3",
        artifact_root=bare / "missing-artifacts",
    )
    assert without_sources.summary.corrected_known_total == receipt.summary.corrected_known_total
    assert without_sources.summary.corrected_known_total == public.direct.known_total_tokens
    run_root = run_artifact_root(scheduler_paths["artifact_root"], run_id)
    events = next(run_root.rglob("*.jsonl"))
    original = events.read_bytes()
    events.write_bytes(original + b"\n")
    tampered = _preview(scheduler_paths)
    assert tampered.summary.conflict >= 1
    assert tampered.fitness == "conflict"
    assert tampered.fit_to_publish is False
    events.write_bytes(original)
    restored = _preview(scheduler_paths)
    assert restored.input_digest == receipt.input_digest
    assert restored.proposal_digest == receipt.proposal_digest
    assert receipt.summary.corrected_known_total == public.direct.known_total_tokens
    implementer_corrected = [
        item.corrected.total_tokens
        for item in implementer
        if item.corrected.total_tokens is not None
    ]
    assert implementer_corrected
    assert sum(implementer_corrected) == corrected
    observed = [
        item.observed_cumulative.total_tokens
        for item in implementer
        if item.observed_cumulative.total_tokens is not None
    ]
    assert observed


def test_h03_h04_batch_size_redaction_truncation_and_backfill_invariants(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    full = _preview(scheduler_paths, batch_size=100)
    paged = _preview(scheduler_paths, batch_size=1)
    assert full.input_digest == paged.input_digest
    assert full.proposal_digest == paged.proposal_digest
    assert full.summary == paged.summary
    assert paged.page_count == 1
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    assert text.exit_code == 0, text.stderr
    payload = json.loads(text.stdout)
    blob = json.dumps(payload)
    assert "session_id" not in blob
    assert "/home/" not in blob
    assert "prompt" not in blob
    truncated = _preview(scheduler_paths, max_attempts=1)
    assert truncated.inventory_complete is False
    assert truncated.fit_to_publish is False
    assert truncated.fitness == "blocked"
    repeated = _preview(scheduler_paths, batch_size=100)
    assert repeated.input_digest == full.input_digest
    assert repeated.proposal_digest == full.proposal_digest
    backfill = run_usage_backfill(
        parse_usage_backfill_request(
            all_runs=False,
            run_id=run_id,
            project_name=None,
            check=True,
            apply=False,
            batch_size=32,
            max_attempts=100,
            resume_job_id=None,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert backfill.statistically_ready is True
    started = _submit(git_repo, scheduler_paths, prompt="second isolated run")
    start_run(started, db_path=scheduler_paths["db_path"])
    mixed = _preview(scheduler_paths)
    assert mixed.summary.runs >= 2
    store = SqliteSchedulerStore.open_readonly(scheduler_paths["db_path"])
    with store.begin_read() as conn:
        facts = conn.execute("SELECT COUNT(*) FROM scheduler_usage_attempt_facts").fetchone()[0]
    assert facts >= 1


def test_h01_h03_successor_gap_batch_and_active_classification(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "delta.txt")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail_after_usage,success")
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps(
            [
                {
                    "input_tokens": 80,
                    "output_tokens": 20,
                    "cached_input_tokens": 33,
                    "total_tokens": 100,
                },
                {
                    "input_tokens": 125,
                    "output_tokens": 35,
                    "cached_input_tokens": 40,
                    "total_tokens": 160,
                },
                {
                    "input_tokens": 161,
                    "output_tokens": 49,
                    "cached_input_tokens": 52,
                    "total_tokens": 210,
                },
            ]
        ),
    )
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    retry = ImplementerRetryService(
        tick.store, tick.artifacts, now_factory=lambda: datetime(2026, 10, 14, 12, tzinfo=UTC)
    ).retry(source, force=True)
    successor = retry.run_id
    _run_until(tick, successor, "completed", limit=160)
    public = scheduler_usage(successor, **scheduler_paths)
    _checkpoint(scheduler_paths["db_path"])
    full = _preview(scheduler_paths, batch_size=100)
    paged = _preview(scheduler_paths, batch_size=1)
    assert full.input_digest == paged.input_digest
    assert full.proposal_digest == paged.proposal_digest
    lineage = scheduler_usage(successor, **scheduler_paths).recovery_lineage.known_total_tokens
    assert public.direct.known_total_tokens == 50
    assert lineage == 210
    implementer = [
        item
        for item in full.attempts
        if item.role == "implementer" and item.original.total_tokens is not None
    ]
    originals = sorted(item.original.total_tokens or 0 for item in implementer)
    observed = sorted(
        item.observed_cumulative.total_tokens or 0
        for item in implementer
        if item.observed_cumulative.total_tokens is not None
    )
    corrected = sorted(
        item.corrected.total_tokens or 0
        for item in implementer
        if item.corrected.total_tokens is not None
    )
    assert originals == [100, 160, 210]
    assert observed == [100, 160, 210]
    assert corrected == [50, 60, 100]
    assert any(
        "codex_historical_cumulative_overlap" in item.exclusion_causes for item in implementer
    )
    assert full.summary.original_known_total == 470
    assert full.summary.corrected_known_total == 210
    assert ("implementer", 210) in full.summary.corrected_by_role
    assert sum(total for _model, total in full.summary.corrected_by_model) == 210
    assert sum(total for _lineage, total in full.summary.corrected_by_lineage) == 210
    assert full.summary.lineages >= 1
    assert full.summary.excluded_total == 260


def test_h01_active_attempt_is_inventoried_without_writes(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "active.txt")
    run_id = _submit(git_repo, scheduler_paths)
    start_run(run_id, db_path=scheduler_paths["db_path"])
    hold = _tick(
        git_repo,
        scheduler_paths,
        backend=FakeAgentProcessBackend(default_scenario=FakeAttemptScenario(active_ticks=50)),
    )
    for _ in range(12):
        hold.run_once()
        with sqlite3.connect(scheduler_paths["db_path"]) as conn:
            active_rows = conn.execute(
                "SELECT COUNT(*) FROM scheduler_attempts WHERE status IN ('launching','active')"
            ).fetchone()[0]
        if active_rows:
            break
    _checkpoint(scheduler_paths["db_path"])
    receipt = _preview(scheduler_paths)
    assert receipt.summary.active >= 1
    assert receipt.summary.pending >= 1
    assert receipt.fit_to_publish is False


def test_h01_schema_22_with_prior_facts_and_wal_sidecar_guard(
    git_repo, scheduler_paths, monkeypatch, isolated_xdg
) -> None:
    _complete_codex(git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B)
    _checkpoint(scheduler_paths["db_path"])
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    before = scheduler_paths["db_path"].read_bytes()
    receipt = _preview(scheduler_paths)
    assert receipt.base_schema_version == 22
    assert receipt.summary.attempts >= 1
    assert scheduler_paths["db_path"].read_bytes() == before
    wal = Path(str(scheduler_paths["db_path"]) + "-wal")
    shm = Path(str(scheduler_paths["db_path"]) + "-shm")
    wal.write_bytes(b"uncheckpointed")
    if shm.exists():
        shm.unlink()
    try:
        run_usage_recalculate(
            parse_usage_recalculate_request(all_runs=True, check=True),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        raise AssertionError("preview opened a WAL without an existing sidecar")
    except SchedulerEngineError:
        pass
    assert not shm.exists()
    wal.unlink()
    unused = isolated_xdg / "unused"
    assert not unused.exists()


def test_h02_missing_digest_uncontained_cli_and_fabricated_hash(
    git_repo, scheduler_paths, monkeypatch, isolated_xdg, fake_clis, tmp_path
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    modern = _preview(scheduler_paths)
    implementer = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    )
    events = next(run_artifact_root(scheduler_paths["artifact_root"], run_id).rglob("*.jsonl"))
    fabricated = hashlib.sha256(events.read_bytes()).hexdigest()

    def drop_digest(payload: dict[str, object]) -> None:
        payload.pop("events_sha256", None)

    absent_root = scheduler_paths["artifact_root"].with_name("absent-artifacts")
    kept = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=scheduler_paths["db_path"],
        artifact_root=absent_root,
    )
    assert kept.summary.corrected_known_total == modern.summary.corrected_known_total
    _rewrite_stdout(scheduler_paths, implementer, drop_digest)
    contradicted = _preview(scheduler_paths)
    contradicted_item = next(
        item for item in contradicted.attempts if item.attempt_id == implementer["attempt_id"]
    )
    assert contradicted_item.classification == "conflict"
    assert contradicted.fitness == "conflict"
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    historical = _preview(scheduler_paths)
    candidate = next(
        item for item in historical.attempts if item.attempt_id == implementer["attempt_id"]
    )
    assert candidate.classification == "unverified_candidate"
    assert "codex_events_digest_absent" in candidate.missing_evidence
    assert candidate.corrected.total_tokens is None
    assert fabricated not in candidate.source_digests
    assert historical.summary.unverified_candidate >= 1

    def escape(payload: dict[str, object]) -> None:
        payload["events_path"] = "../escape.jsonl"
        payload["events_sha256"] = fabricated

    # Restore a digest so the uncontained path is the failing check.
    _rewrite_stdout(scheduler_paths, implementer, escape)
    escaped = _preview(scheduler_paths)
    escaped_item = next(
        item for item in escaped.attempts if item.attempt_id == implementer["attempt_id"]
    )
    assert escaped_item.classification == "conflict"
    assert escaped.fitness == "conflict"
    assert escaped.fit_to_publish is False
    del isolated_xdg, fake_clis, tmp_path


def test_h01_h02_sdk_publisher_and_cli_candidate(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 7380,
                "output_tokens": 139,
                "cache_read_tokens": 2560,
                "cache_write_tokens": 0,
                "total_tokens": 7519,
                "reasoning_tokens": 118,
            }
        ),
    )
    sdk_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo,
        isolated_xdg,
        monkeypatch,
        tmp_path,
        short_name="CLI candidate preview",
    )
    _tick_until_kind(tick, store, sdk_id, "completed")
    _checkpoint(db)
    complete = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    public = scheduler_usage(sdk_id, db_path=db, artifact_root=artifacts)
    assert public.direct.known_total_tokens is not None
    assert complete.summary.corrected_known_total == public.direct.known_total_tokens
    assert complete.summary.known >= 1
    assert complete.summary.non_inference >= 1
    cursor = next(
        row for row in _attempt_rows(db, sdk_id) if str(row["effect_kind"]) == "cursor.run_turn"
    )
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE run_id = ?", (sdk_id,))
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE run_id = ?", (sdk_id,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def cli_usage(payload: dict[str, object]) -> None:
        payload["usage"] = {
            "inputTokens": 11,
            "outputTokens": 7,
            "cacheReadTokens": 3,
            "cacheWriteTokens": 2,
        }
        payload["runtime"] = "cli"

    _rewrite_stdout({"db_path": db, "artifact_root": artifacts}, cursor, cli_usage)
    cli_receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    cli_item = next(
        item for item in cli_receipt.attempts if item.attempt_id == cursor["attempt_id"]
    )
    assert cli_item.classification == "unverified_candidate"
    assert cli_item.corrected.total_tokens is None
    assert cli_item.observed_cumulative.input_tokens == 11
    assert "cursor_cli_cache_semantics_unproven" in cli_item.diagnostics
    assert cli_receipt.summary.corrected_known_total != complete.summary.corrected_known_total


def test_h03_two_models_session_across_batch_and_text_output(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    first, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    prompt = (FIXTURE_REPO / "docs/plans/prompt_sample-plan.txt").read_text(encoding="utf-8")
    with patch("sys.stdin", StringIO(prompt)):
        second = submit_run(
            SubmitOptions(
                short_name="Second model",
                repo_path=git_repo,
                plan_path=Path("docs/plans/sample-plan.md"),
                prompt_source_path=Path("docs/plans/prompt_sample-plan.txt"),
                implementer_provider="codex",
                implementer_model="gpt-5.5",
                implementer_reasoning_effort="xhigh",
                codex_review_model="gpt-6.1-sol",
                codex_review_reasoning_effort="high",
                max_review_iterations=3,
                db_path=scheduler_paths["db_path"],
                artifact_root=scheduler_paths["artifact_root"],
                resubmission_id="31a30000-0000-4000-8000-000000000031",
            )
        ).run_id
    start_run(second, db_path=scheduler_paths["db_path"])
    _run_until(_tick(git_repo, scheduler_paths), second, "completed")
    _checkpoint(scheduler_paths["db_path"])
    full = _preview(scheduler_paths, batch_size=100)
    paged = _preview(scheduler_paths, batch_size=1)
    assert full.input_digest == paged.input_digest
    assert full.proposal_digest == paged.proposal_digest
    models = {item.configured_model for item in full.attempts if item.configured_model}
    assert "gpt-5.6-sol" in models
    assert "gpt-6.1-sol" in models
    assert first in {item.run_id for item in full.attempts}
    assert second in {item.run_id for item in full.attempts}
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    assert text.exit_code == 0, text.stderr
    assert "usage recalculate check" in text.stdout
    assert "session_id" not in text.stdout
    assert "/home/" not in text.stdout


D02_A = {
    "input_tokens": 80,
    "output_tokens": 20,
    "cached_input_tokens": 33,
    "total_tokens": 100,
}
D02_B = {
    "input_tokens": 125,
    "output_tokens": 35,
    "cached_input_tokens": 40,
    "total_tokens": 160,
}
D02_C = {
    "input_tokens": 161,
    "output_tokens": 49,
    "cached_input_tokens": 52,
    "total_tokens": 210,
}


def _implementer_known(receipt) -> int:
    return sum(
        item.corrected.total_tokens or 0
        for item in receipt.attempts
        if item.role == "implementer" and item.corrected.total_tokens is not None
    )


def test_f01_d02_failure_gap_historical_evaluator_schema_23_and_22(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "gap.txt")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success,success")
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,findings,no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([D02_A, None, D02_B, D02_C]),
    )
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    assert _drive_until_blocked(tick, source).block_reason_kind == "codex_implementer_failure"
    retry = ImplementerRetryService(
        tick.store, tick.artifacts, now_factory=lambda: datetime(2026, 10, 14, 12, tzinfo=UTC)
    ).retry(source, force=True)
    _run_until(tick, retry.run_id, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    modern = _preview(scheduler_paths, batch_size=100)
    assert _implementer_known(modern) == 150
    after_gap = [
        item.corrected.total_tokens
        for item in modern.attempts
        if item.role == "implementer" and item.corrected.total_tokens == 50
    ]
    assert after_gap == [50]
    gap_item = next(
        item
        for item in modern.attempts
        if item.role == "implementer"
        and item.classification == "unknown"
        and item.corrected.total_tokens is None
    )
    assert gap_item.correctable is False
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    historical = _preview(scheduler_paths, batch_size=100)
    assert historical.base_schema_version == 22
    assert _implementer_known(historical) == 150
    assert [
        item.corrected.total_tokens
        for item in historical.attempts
        if item.role == "implementer" and item.corrected.total_tokens == 50
    ] == [50]
    historical_gap = next(
        item
        for item in historical.attempts
        if item.role == "implementer"
        and item.classification == "unknown"
        and item.corrected.total_tokens is None
    )
    assert historical_gap.correctable is False


def test_f02_schema_22_legacy_cumulatives_are_not_corrected_without_sources(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "delta.txt")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail_after_usage,success")
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps(
            [
                {
                    "input_tokens": 80,
                    "output_tokens": 20,
                    "cached_input_tokens": 33,
                    "total_tokens": 100,
                },
                {
                    "input_tokens": 125,
                    "output_tokens": 35,
                    "cached_input_tokens": 40,
                    "total_tokens": 160,
                },
                {
                    "input_tokens": 161,
                    "output_tokens": 49,
                    "cached_input_tokens": 52,
                    "total_tokens": 210,
                },
            ]
        ),
    )
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    retry = ImplementerRetryService(
        tick.store, tick.artifacts, now_factory=lambda: datetime(2026, 10, 14, 12, tzinfo=UTC)
    ).retry(source, force=True)
    _run_until(tick, retry.run_id, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    modern = _preview(scheduler_paths, batch_size=100)
    assert modern.summary.corrected_known_total == 210
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    bare = tmp_path / "schema22-bare"
    bare.mkdir()
    shutil.copy2(scheduler_paths["db_path"], bare / "engine.sqlite3")
    without_sources = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=bare / "engine.sqlite3",
        artifact_root=bare / "missing-artifacts",
    )
    originals = [
        item.original.total_tokens
        for item in without_sources.attempts
        if item.role == "implementer" and item.original.total_tokens is not None
    ]
    assert sorted(originals) == [100, 160, 210]
    assert without_sources.summary.corrected_known_total != 470
    assert _implementer_known(without_sources) == 0
    with_sources = _preview(scheduler_paths, batch_size=100)
    assert _implementer_known(with_sources) == 210


def test_f02_schema_23_legacy_rows_reconstruct_separately(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO scheduler_codex_usage_legacy(attempt_id)
            SELECT attempt_id FROM scheduler_attempts
            WHERE run_id = ? AND component = 'codex_implementer'
            """,
            (run_id,),
        )
        conn.execute(
            "DELETE FROM scheduler_codex_usage_active WHERE attempt_id IN (SELECT attempt_id FROM scheduler_codex_usage_legacy)"
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = _preview(scheduler_paths)
    implementer = next(
        item for item in receipt.attempts if item.run_id == run_id and item.role == "implementer"
    )
    assert implementer.original.total_tokens == 100
    assert implementer.corrected.total_tokens == 100
    assert implementer.observed_cumulative.total_tokens == 100


@pytest.mark.parametrize("column", ["binding_sha256", "completion_fence_id", "source_digest"])
def test_f05_corrupt_committed_binding_fails_preview(
    git_repo, scheduler_paths, monkeypatch, column
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        attempt = conn.execute(
            "SELECT logical_attempt_id FROM scheduler_usage_observations WHERE role='implementer'"
        ).fetchone()[0]
        conn.execute(
            f"UPDATE scheduler_usage_observations SET {column}=? WHERE logical_attempt_id=?",
            ("f" * 64, attempt),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = _preview(scheduler_paths)
    item = next(row for row in receipt.attempts if row.attempt_id == attempt)
    assert item.classification == "conflict"
    assert receipt.fitness == "conflict"
    assert receipt.fit_to_publish is False
    del run_id


def test_f09_partial_source_loss_keeps_debt_in_preview(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    removed = _drop_one_bound_observation(monkeypatch, scheduler_paths["artifact_root"])
    monkeypatch.setattr(
        "ai_dev_loop.scheduler.application.usage_ingestion._historical_codex_observations",
        lambda **_kwargs: ([], False),
    )
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=[[_IMPLEMENTER_USAGE, _CORRECTION_USAGE]],
        review_usage=[_REVIEW_USAGE],
    )
    assert len(removed) == 1
    _checkpoint(scheduler_paths["db_path"])
    receipt = _preview(scheduler_paths)
    implementer = next(
        item for item in receipt.attempts if item.run_id == run_id and item.role == "implementer"
    )
    assert implementer.classification == "debt"
    assert implementer.original.total_tokens in {10, 110}
    assert receipt.summary.debt >= 1
    assert receipt.summary.pending >= 1
    assert receipt.fit_to_publish is False
    assert receipt.fitness != "ready"


def test_f08_wal_states_do_not_mutate_sqlite_files(isolated_xdg: Path) -> None:
    database = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    database.parent.mkdir(parents=True)
    SqliteSchedulerStore(database)
    request = parse_usage_recalculate_request(all_runs=True, check=True)

    def snapshot() -> dict[str, tuple[int, int, str]]:
        found: dict[str, tuple[int, int, str]] = {}
        for path in sorted(database.parent.glob("engine.sqlite3*")):
            found[path.name] = (
                path.stat().st_mode,
                path.stat().st_size,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        return found

    _checkpoint(database)
    before = snapshot()
    receipt = run_usage_recalculate(
        request, db_path=database, artifact_root=isolated_xdg / "unused-artifacts"
    )
    assert receipt.inventory_complete is True
    assert snapshot() == before

    writer = sqlite3.connect(database)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE IF NOT EXISTS wal_probe(value INTEGER)")
    writer.execute("INSERT INTO wal_probe(value) VALUES (1)")
    writer.commit()
    wal = Path(str(database) + "-wal")
    shm = Path(str(database) + "-shm")
    assert wal.exists() and wal.stat().st_size > 0
    before_wal = snapshot()
    with pytest.raises(SchedulerEngineError, match="uncheckpointed WAL"):
        run_usage_recalculate(
            request, db_path=database, artifact_root=isolated_xdg / "unused-artifacts"
        )
    assert snapshot() == before_wal
    if shm.exists():
        shm_before = shm.read_bytes()
        mode_before = shm.stat().st_mode
    writer.close()
    if shm.exists():
        assert shm.read_bytes() == shm_before
        assert shm.stat().st_mode == mode_before

    _checkpoint(database)
    if wal.exists() and wal.stat().st_size == 0:
        pass
    before_missing = snapshot()
    if shm.exists():
        shm.unlink()
    wal.write_bytes(b"pending-wal-bytes")
    with pytest.raises(SchedulerEngineError, match="uncheckpointed WAL"):
        run_usage_recalculate(
            request, db_path=database, artifact_root=isolated_xdg / "unused-artifacts"
        )
    assert not shm.exists()
    wal.unlink()
    after_missing = snapshot()
    assert "engine.sqlite3-shm" not in after_missing
    del before_missing


def test_f04_sdk_replay_counts_twenty_once_without_cursor_facts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON",
        json.dumps(
            [
                {
                    "input_tokens": 8,
                    "output_tokens": 4,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "total_tokens": 12,
                },
                {
                    "input_tokens": 5,
                    "output_tokens": 3,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "total_tokens": 8,
                },
            ]
        ),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 13,
                "output_tokens": 7,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 20,
            }
        ),
    )
    sdk_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Replay preview"
    )
    _tick_until_kind(tick, store, sdk_id, "completed")
    _checkpoint(db)
    intact = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    cursor_known = [
        item.corrected.total_tokens
        for item in intact.attempts
        if item.provider == "cursor" and item.corrected.total_tokens is not None
    ]
    assert cursor_known == [20]
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    reconstructed = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    reconstructed_known = [
        item.corrected.total_tokens
        for item in reconstructed.attempts
        if item.provider == "cursor" and item.corrected.total_tokens is not None
    ]
    assert reconstructed_known == [20]


def test_f04_late_sdk_replay_counts_twenty_once_without_cursor_facts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON",
        json.dumps(
            [
                {
                    "input_tokens": 13,
                    "output_tokens": 7,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                    "total_tokens": 20,
                }
            ]
        ),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 13,
                "output_tokens": 7,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 20,
            }
        ),
    )
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", "[]")
    sdk_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Late replay preview"
    )
    _tick_until_kind(tick, store, sdk_id, "completed", limit=160)
    _checkpoint(db)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    reconstructed = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    reconstructed_known = [
        item.corrected.total_tokens
        for item in reconstructed.attempts
        if item.provider == "cursor" and item.corrected.total_tokens is not None
    ]
    assert reconstructed_known == [20]
    assert reconstructed.summary.publishers >= 1
    assert reconstructed.publisher_keys


def test_f07_cli_counter_change_invalidates_fingerprint_without_total_change(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 7380,
                "output_tokens": 139,
                "cache_read_tokens": 2560,
                "cache_write_tokens": 0,
                "total_tokens": 7519,
                "reasoning_tokens": 118,
            }
        ),
    )
    sdk_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="CLI fingerprint"
    )
    _tick_until_kind(tick, store, sdk_id, "completed")
    cursor = next(
        row for row in _attempt_rows(db, sdk_id) if str(row["effect_kind"]) == "cursor.run_turn"
    )
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE run_id = ?", (sdk_id,))
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE run_id = ?", (sdk_id,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def cli_usage(payload: dict[str, object]) -> None:
        payload["usage"] = {
            "inputTokens": 11,
            "outputTokens": 7,
            "cacheReadTokens": 3,
            "cacheWriteTokens": 2,
        }
        payload["runtime"] = "cli"

    _rewrite_stdout({"db_path": db, "artifact_root": artifacts}, cursor, cli_usage)
    first = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )

    def changed(payload: dict[str, object]) -> None:
        payload["usage"] = {
            "inputTokens": 99,
            "outputTokens": 7,
            "cacheReadTokens": 3,
            "cacheWriteTokens": 2,
        }
        payload["runtime"] = "cli"

    cursor = next(
        row for row in _attempt_rows(db, sdk_id) if str(row["effect_kind"]) == "cursor.run_turn"
    )
    _rewrite_stdout({"db_path": db, "artifact_root": artifacts}, cursor, changed)
    second = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    assert first.summary.corrected_known_total == second.summary.corrected_known_total
    assert first.input_digest != second.input_digest
    assert first.proposal_digest != second.proposal_digest


def test_f06_missing_envelope_symlink_and_absent_tree_are_classified(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    implementer = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    )
    run_root = run_artifact_root(scheduler_paths["artifact_root"], run_id)
    result = run_root / str(implementer["result_artifact_path"])
    original = result.read_bytes()
    result.unlink()
    missing = _preview(scheduler_paths)
    missing_item = next(
        item for item in missing.attempts if item.attempt_id == implementer["attempt_id"]
    )
    assert missing_item.corrected.total_tokens == 100
    assert missing_item.classification == "known"
    assert missing.fitness != "conflict"
    result.write_bytes(original)
    os.chmod(result, 0o600)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        source_rel = conn.execute(
            """
            SELECT source_relative_path FROM scheduler_usage_observations
            WHERE logical_attempt_id = ?
            """,
            (str(implementer["attempt_id"]),),
        ).fetchone()[0]
    events = run_root / str(source_rel)
    target = tmp_path / "symlink-target.jsonl"
    target.write_bytes(events.read_bytes())
    events.unlink()
    events.symlink_to(target)
    linked = _preview(scheduler_paths)
    linked_item = next(
        item for item in linked.attempts if item.attempt_id == implementer["attempt_id"]
    )
    assert linked_item.classification == "conflict"
    events.unlink()
    events.write_bytes(target.read_bytes())
    os.chmod(events, 0o600)
    bare = tmp_path / "no-tree"
    bare.mkdir()
    shutil.copy2(scheduler_paths["db_path"], bare / "engine.sqlite3")
    absent = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=bare / "engine.sqlite3",
        artifact_root=bare / "missing-artifacts",
    )
    assert absent.summary.corrected_known_total is not None
    assert absent.fitness != "conflict"


def test_f10_rollout_and_cli_output_redact_private_canaries(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    implementer = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    )

    def poison(payload: dict[str, object]) -> None:
        payload["usage_rollout_error"] = (
            "/home/secret/session prompt\nmultiline-canary session_id=abc"
        )

    _rewrite_stdout(scheduler_paths, implementer, poison)
    receipt = _preview(scheduler_paths)
    blob = json.dumps(receipt.model_dump(mode="json"))
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    json_out = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    for surface in (blob, text.stdout, text.stderr, json_out.stdout, json_out.stderr):
        assert "/home/secret" not in surface
        assert "multiline-canary" not in surface
        assert "session_id=abc" not in surface
        assert "prompt" not in surface
    del run_id


def test_f03_foreign_identity_and_scope_are_not_restored(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    implementer = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    )

    def foreign(payload: dict[str, object]) -> None:
        payload["session_id"] = "foreign-session-id"
        payload["thread_id"] = "other-thread"

    _rewrite_stdout(scheduler_paths, implementer, foreign)
    receipt = _preview(scheduler_paths)
    item = next(row for row in receipt.attempts if row.attempt_id == implementer["attempt_id"])
    assert item.classification == "conflict"
    assert item.corrected.total_tokens is None
    assert item.original.total_tokens == 100


def _rebind_attempt_source_digest(database: Path, attempt_id: str, digest: str) -> None:
    with sqlite3.connect(database) as conn:
        conn.row_factory = sqlite3.Row
        observations = list(
            conn.execute(
                """
                SELECT observation_id, provenance_json
                FROM scheduler_usage_observations
                WHERE logical_attempt_id = ?
                """,
                (attempt_id,),
            )
        )
        for observed in observations:
            provenance = json.loads(str(observed["provenance_json"]))
            if isinstance(provenance, dict) and "source_digest" in provenance:
                provenance["source_digest"] = digest
                encoded = json.dumps(provenance, separators=(",", ":"), sort_keys=True)
            else:
                encoded = str(observed["provenance_json"])
            conn.execute(
                """
                UPDATE scheduler_usage_observations
                SET source_digest = ?, provenance_json = ?
                WHERE observation_id = ?
                """,
                (digest, encoded, observed["observation_id"]),
            )
        fact = conn.execute(
            """
            SELECT source_paths, source_digests, provenance_json
            FROM scheduler_usage_attempt_facts
            WHERE logical_attempt_id = ?
            """,
            (attempt_id,),
        ).fetchone()
        if fact is not None:
            paths = json.loads(str(fact["source_paths"]))
            digests = [digest] * len(paths) if isinstance(paths, list) and paths else [digest]
            provenance = json.loads(str(fact["provenance_json"]))
            if isinstance(provenance, dict):
                if "source_digests" in provenance:
                    provenance["source_digests"] = digests
                encoded_fact = json.dumps(provenance, separators=(",", ":"), sort_keys=True)
            else:
                encoded_fact = str(fact["provenance_json"])
            conn.execute(
                """
                UPDATE scheduler_usage_attempt_facts
                SET source_digests = ?, provenance_json = ?
                WHERE logical_attempt_id = ?
                """,
                (json.dumps(digests), encoded_fact, attempt_id),
            )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _rewrite_events(paths: dict[str, Path], row: sqlite3.Row, mutator) -> None:
    run_root = run_artifact_root(paths["artifact_root"], str(row["run_id"]))
    with sqlite3.connect(paths["db_path"]) as conn:
        source_rel = conn.execute(
            """
            SELECT source_relative_path FROM scheduler_usage_observations
            WHERE logical_attempt_id = ?
            """,
            (str(row["attempt_id"]),),
        ).fetchone()
    events = run_root / str(source_rel[0] if source_rel else "")
    if not events.is_file():
        events = next(run_root.rglob("*.jsonl"))
    payload = events.read_text(encoding="utf-8")
    events.write_text(mutator(payload), encoding="utf-8")
    os.chmod(events, 0o600)
    digest = hashlib.sha256(events.read_bytes()).hexdigest()

    def bind(stdout: dict[str, object]) -> None:
        stdout["events_sha256"] = digest
        if not stdout.get("events_path"):
            stdout["events_path"] = str(events.relative_to(run_root))

    _rewrite_stdout(paths, row, bind)
    with sqlite3.connect(paths["db_path"]) as conn:
        conn.row_factory = sqlite3.Row
        attempt = conn.execute(
            "SELECT * FROM scheduler_attempts WHERE attempt_id = ?",
            (str(row["attempt_id"]),),
        ).fetchone()
        envelope = str(attempt["completion_envelope_sha256"])
        fence = attempt["completion_fence_id"]
        conn.execute(
            """
            UPDATE scheduler_usage_observations
            SET binding_kind = 'completion_envelope', binding_sha256 = ?, completion_fence_id = ?
            WHERE logical_attempt_id = ?
            """,
            (envelope, fence, str(row["attempt_id"])),
        )
        conn.execute(
            """
            UPDATE scheduler_usage_attempt_facts
            SET binding_kind = 'completion_envelope', binding_sha256 = ?, completion_fence_id = ?
            WHERE logical_attempt_id = ?
            """,
            (envelope, fence, str(row["attempt_id"])),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    _rebind_attempt_source_digest(paths["db_path"], str(row["attempt_id"]), digest)


def test_f01_decrease_and_reused_origin_are_not_attributed(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(CUMULATIVE[:2]))
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=CUMULATIVE[:2],
        review_usage=B,
        review_sequence="findings,no_findings",
        implementer_sequence="success,success",
    )
    _checkpoint(scheduler_paths["db_path"])
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    second = [
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    ][-1]

    def decrease(text: str) -> str:
        lines = []
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                lines.append(line)
                continue
            usage = event.get("usage") if isinstance(event, dict) else None
            if isinstance(usage, dict) and usage.get("total_tokens") == 160:
                usage["input_tokens"] = 10
                usage["output_tokens"] = 5
                usage["total_tokens"] = 15
            lines.append(json.dumps(event) if isinstance(event, dict) else line)
        return "\n".join(lines) + "\n"

    _rewrite_events(scheduler_paths, second, decrease)
    receipt = _preview(scheduler_paths, batch_size=100)
    item = next(row for row in receipt.attempts if row.attempt_id == second["attempt_id"])
    assert item.corrected.total_tokens is None
    assert item.classification == "unknown"


def test_f01_reused_origin_is_not_a_fresh_zero(git_repo, scheduler_paths, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SESSION_ID", "019def00-0000-0000-0000-0000000000c1")
    first, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    prompt = (FIXTURE_REPO / "docs/plans/prompt_sample-plan.txt").read_text(encoding="utf-8")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(A))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON", json.dumps(B))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    with patch("sys.stdin", StringIO(prompt)):
        reused = submit_run(
            SubmitOptions(
                short_name="Reused origin",
                repo_path=git_repo,
                plan_path=Path("docs/plans/sample-plan.md"),
                prompt_source_path=Path("docs/plans/prompt_sample-plan.txt"),
                implementer_provider="codex",
                implementer_model="gpt-5.5",
                implementer_reasoning_effort="xhigh",
                codex_review_model="gpt-5.6-sol",
                codex_review_reasoning_effort="high",
                max_review_iterations=3,
                db_path=scheduler_paths["db_path"],
                artifact_root=scheduler_paths["artifact_root"],
                resubmission_id="31a30000-0000-4000-8000-000000000032",
            )
        ).run_id
    start_run(reused, db_path=scheduler_paths["db_path"])
    _run_until(_tick(git_repo, scheduler_paths), reused, "completed")
    _checkpoint(scheduler_paths["db_path"])
    reused_receipt = _preview(scheduler_paths, batch_size=100)
    reused_item = next(
        row for row in reused_receipt.attempts if row.run_id == reused and row.role == "implementer"
    )
    assert reused_item.corrected.total_tokens is None
    assert reused_item.classification == "unknown"
    assert "codex_unverified_origin" in reused_item.diagnostics
    assert reused_item.correctable is False
    first_root = run_artifact_root(scheduler_paths["artifact_root"], first)
    shutil.rmtree(first_root)
    for schema in ("migrated", "schema22"):
        if schema == "schema22":
            _downgrade_to_schema_22(scheduler_paths["db_path"])
        absent = _preview(scheduler_paths, batch_size=100)
        second = next(
            row for row in absent.attempts if row.run_id == reused and row.role == "implementer"
        )
        assert second.corrected.total_tokens is None
        assert second.classification == "unknown"
        assert "codex_unverified_origin" in second.diagnostics


def test_f02_absent_sources_keep_verified_cursor_and_modern_codex(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 13,
                "output_tokens": 7,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 20,
            }
        ),
    )
    sdk_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Cursor retain"
    )
    _tick_until_kind(tick, store, sdk_id, "completed")
    _checkpoint(db)
    intact = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    bare = tmp_path / "cursor-bare"
    bare.mkdir()
    shutil.copy2(db, bare / "engine.sqlite3")
    kept = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=bare / "engine.sqlite3",
        artifact_root=bare / "missing-artifacts",
    )
    assert kept.summary.corrected_known_total == intact.summary.corrected_known_total
    cursor = next(
        item
        for item in kept.attempts
        if item.provider == "cursor" and item.corrected.total_tokens is not None
    )
    assert cursor.corrected.total_tokens == 20
    del sdk_id


def test_f03_scope_interval_and_rollout_rules(git_repo, scheduler_paths, monkeypatch) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'codex'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'codex'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    implementer = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    )

    def mixed(payload: dict[str, object]) -> None:
        payload["usage_counter_scope"] = "turn"

    _rewrite_stdout(scheduler_paths, implementer, mixed)
    mixed_receipt = _preview(scheduler_paths)
    mixed_item = next(
        row for row in mixed_receipt.attempts if row.attempt_id == implementer["attempt_id"]
    )
    assert mixed_item.corrected.total_tokens is None
    assert mixed_item.classification == "unknown"
    assert "codex_scope_unverified" in mixed_item.diagnostics

    def truncated(payload: dict[str, object]) -> None:
        payload["stdout_truncated"] = True
        payload["usage_counter_scope"] = "session"

    _rewrite_stdout(scheduler_paths, implementer, truncated)
    partial = _preview(scheduler_paths)
    partial_item = next(
        row for row in partial.attempts if row.attempt_id == implementer["attempt_id"]
    )
    assert partial_item.classification == "partial"

    def rollout_conflict(payload: dict[str, object]) -> None:
        payload["stdout_truncated"] = False
        raw = payload.get("usage_rollout")
        if isinstance(raw, dict) and isinstance(raw.get("end"), dict):
            raw["end"]["input_tokens"] = 1
            raw["end"]["total_tokens"] = 1

    stdout = json.loads(
        (
            run_artifact_root(scheduler_paths["artifact_root"], run_id)
            / str(implementer["stdout_artifact_path"])
        ).read_text()
    )
    del stdout, rollout_conflict


def test_f03_rollout_stdout_conflict_and_intra_capture_decrease(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    rollout_usage = [{"input_tokens": 100, "output_tokens": 0, "total_tokens": 100}]
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=rollout_usage,
        review_usage=B,
    )
    _checkpoint(scheduler_paths["db_path"])
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    implementer = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    )
    stdout = json.loads(
        (
            run_artifact_root(scheduler_paths["artifact_root"], run_id)
            / str(implementer["stdout_artifact_path"])
        ).read_text()
    )
    assert isinstance(stdout.get("usage_rollout"), dict)

    def intra_decrease(text: str) -> str:
        extra = {
            "type": "turn.completed",
            "usage": {"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
        }
        return text.rstrip() + "\n" + json.dumps(extra) + "\n"

    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        source_rel = conn.execute(
            """
            SELECT source_relative_path FROM scheduler_usage_observations
            WHERE logical_attempt_id = ?
            """,
            (str(implementer["attempt_id"]),),
        ).fetchone()[0]
    events = run_artifact_root(scheduler_paths["artifact_root"], run_id) / str(source_rel)
    original_bytes = events.read_bytes()
    original_digest = hashlib.sha256(original_bytes).hexdigest()
    _rewrite_events(scheduler_paths, implementer, intra_decrease)
    decreased = _preview(scheduler_paths)
    decreased_item = next(
        row for row in decreased.attempts if row.attempt_id == implementer["attempt_id"]
    )
    assert decreased_item.corrected.total_tokens is None
    events.write_bytes(original_bytes)
    os.chmod(events, 0o600)

    def restore_events(payload: dict[str, object]) -> None:
        payload["events_sha256"] = original_digest

    _rewrite_stdout(scheduler_paths, implementer, restore_events)
    _rebind_attempt_source_digest(
        scheduler_paths["db_path"], str(implementer["attempt_id"]), original_digest
    )

    def rollout_conflict(payload: dict[str, object]) -> None:
        raw = payload.get("usage_rollout")
        assert isinstance(raw, dict) and isinstance(raw.get("end"), dict)
        raw["end"]["input_tokens"] = 1
        raw["end"]["total_tokens"] = 1

    _rewrite_stdout(scheduler_paths, implementer, rollout_conflict)
    conflicted = _preview(scheduler_paths)
    conflict_item = next(
        row for row in conflicted.attempts if row.attempt_id == implementer["attempt_id"]
    )
    assert conflict_item.classification == "conflict"
    assert conflict_item.corrected.total_tokens is None


def test_f04_unsent_preflight_is_not_applicable(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv("FAKE_CURSOR_SDK_TURN_PREFLIGHT_FAILURE", "1")
    preflight_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Preflight preview"
    )
    _tick_until_kind(tick, store, preflight_id, "blocked")
    _checkpoint(db)
    preflight = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    cursor = next(
        item
        for item in preflight.attempts
        if item.run_id == preflight_id and item.provider == "cursor"
    )
    assert cursor.classification == "not_applicable"
    assert cursor.corrected.total_tokens is None


def test_f04_cursor_identity_preflight_cli_jsonl_and_partial_evidence(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 13,
                "output_tokens": 7,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 20,
            }
        ),
    )
    sdk_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="CLI jsonl preview"
    )
    _tick_until_kind(tick, store, sdk_id, "completed")
    _checkpoint(db)
    cursor_row = next(
        row for row in _attempt_rows(db, sdk_id) if str(row["effect_kind"]) == "cursor.run_turn"
    )
    run_root = run_artifact_root(artifacts, sdk_id)
    original_stdout = json.loads((run_root / str(cursor_row["stdout_artifact_path"])).read_text())
    original_native = original_stdout.get("native_run_id")
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def wrong_identity(payload: dict[str, object]) -> None:
        payload["native_run_id"] = "run-ffffffff-1111-4222-8333-555555555555"

    _rewrite_stdout({"db_path": db, "artifact_root": artifacts}, cursor_row, wrong_identity)
    mismatched = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    wrong = next(
        item for item in mismatched.attempts if item.attempt_id == cursor_row["attempt_id"]
    )
    assert wrong.corrected.total_tokens is None
    assert wrong.classification == "unknown"

    jsonl = run_root / "cursor" / "cli-result.jsonl"
    jsonl.parent.mkdir(parents=True, exist_ok=True)
    jsonl.write_text(
        json.dumps({"type": "assistant", "text": "ignore"})
        + "\n"
        + Path("tests/fixtures/phase31_3_historical/cursor-cli-result.json").read_text(),
        encoding="utf-8",
    )
    os.chmod(jsonl, 0o600)
    digest = hashlib.sha256(jsonl.read_bytes()).hexdigest()
    journal_rel = str(original_stdout.get("journal_path") or "")
    if journal_rel:
        journal = run_root / journal_rel
        original_journal = journal.read_bytes()
        journal.write_bytes(b"\n".join(original_journal.splitlines()[:-1]) + b"\n")
        os.chmod(journal, 0o600)

        def missing_terminal(payload: dict[str, object]) -> None:
            payload["native_run_id"] = original_native
            payload["journal_sha256"] = hashlib.sha256(journal.read_bytes()).hexdigest()

        _rewrite_stdout({"db_path": db, "artifact_root": artifacts}, cursor_row, missing_terminal)
        incomplete = run_usage_recalculate(
            parse_usage_recalculate_request(all_runs=True, check=True),
            db_path=db,
            artifact_root=artifacts,
        )
        terminal_item = next(
            item for item in incomplete.attempts if item.attempt_id == cursor_row["attempt_id"]
        )
        assert terminal_item.corrected.total_tokens is None
        journal.write_bytes(original_journal)
        os.chmod(journal, 0o600)

    def restore_and_cli(payload: dict[str, object]) -> None:
        payload.pop("usage", None)
        payload["native_run_id"] = original_native
        payload["runtime"] = "cli"
        payload["events_path"] = "cursor/cli-result.jsonl"
        payload["events_sha256"] = digest
        payload.pop("metadata_path", None)
        payload.pop("metadata_sha256", None)

    cursor_row = next(
        row for row in _attempt_rows(db, sdk_id) if str(row["effect_kind"]) == "cursor.run_turn"
    )
    _rewrite_stdout({"db_path": db, "artifact_root": artifacts}, cursor_row, restore_and_cli)
    cli_receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    cli_item = next(
        item for item in cli_receipt.attempts if item.attempt_id == cursor_row["attempt_id"]
    )
    assert cli_item.classification == "unverified_candidate"
    assert cli_item.corrected.total_tokens is None
    assert cli_item.observed_cumulative.input_tokens == 11

    def missing_digest(payload: dict[str, object]) -> None:
        payload.pop("events_sha256", None)

    _rewrite_stdout({"db_path": db, "artifact_root": artifacts}, cursor_row, missing_digest)
    missing = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    missing_item = next(
        item for item in missing.attempts if item.attempt_id == cursor_row["attempt_id"]
    )
    assert missing_item.classification == "unverified_candidate"
    assert missing_item.corrected.total_tokens is None
    assert missing.summary.unverified_candidate >= 1
    assert "unverified_candidate" in missing.exclusions
    assert "unverified_candidate" in missing_item.exclusion_causes
    assert "cursor_source_digest_absent" in missing_item.missing_evidence
    assert missing_item.classification != "unknown"
    assert not any("sdk" in code or "recovery" in code for code in missing_item.diagnostics)
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    json_out = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    payload = json.loads(json_out.stdout)
    item = next(row for row in payload["attempts"] if row["attempt_id"] == cursor_row["attempt_id"])
    assert item["classification"] == "unverified_candidate"
    assert item["corrected"]["total_tokens"] is None
    _assert_text_json_parity(text.stdout, payload)


def test_f06_mismatch_symlink_malformed_and_oversized_are_classified(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    implementer = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    )
    run_root = run_artifact_root(scheduler_paths["artifact_root"], run_id)
    stdout = run_root / str(implementer["stdout_artifact_path"])
    original_stdout = stdout.read_bytes()
    stdout.write_bytes(original_stdout + b" ")
    mismatched = _preview(scheduler_paths)
    mismatch_item = next(
        item for item in mismatched.attempts if item.attempt_id == implementer["attempt_id"]
    )
    assert mismatch_item.classification == "conflict"
    stdout.write_bytes(original_stdout)
    os.chmod(stdout, 0o600)

    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        source_rel = conn.execute(
            """
            SELECT source_relative_path FROM scheduler_usage_observations
            WHERE logical_attempt_id = ?
            """,
            (str(implementer["attempt_id"]),),
        ).fetchone()[0]
    events = run_root / str(source_rel)
    original_events = events.read_bytes()
    events.write_bytes(b"{not-json\n")
    os.chmod(events, 0o600)
    digest = hashlib.sha256(events.read_bytes()).hexdigest()

    def bind_malformed(payload: dict[str, object]) -> None:
        payload["events_sha256"] = digest

    _rewrite_stdout(scheduler_paths, implementer, bind_malformed)
    _rebind_attempt_source_digest(
        scheduler_paths["db_path"], str(implementer["attempt_id"]), digest
    )
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    malformed = _preview(scheduler_paths)
    malformed_item = next(
        item for item in malformed.attempts if item.attempt_id == implementer["attempt_id"]
    )
    assert malformed_item.corrected.total_tokens is None
    events.write_bytes(original_events)
    os.chmod(events, 0o600)
    restored = hashlib.sha256(original_events).hexdigest()

    def bind_restored(payload: dict[str, object]) -> None:
        payload["events_sha256"] = restored

    _rewrite_stdout(scheduler_paths, implementer, bind_restored)
    _rebind_attempt_source_digest(
        scheduler_paths["db_path"], str(implementer["attempt_id"]), restored
    )

    events.write_bytes(b"x" * (8 * 1024 * 1024 + 1))
    os.chmod(events, 0o600)
    oversized = _preview(scheduler_paths)
    assert oversized.inventory_complete is False
    assert oversized.fitness == "blocked"
    del tmp_path


def test_f07_binding_and_revision_changes_invalidate_fingerprints(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    first = _preview(scheduler_paths, batch_size=100)
    paged = _preview(scheduler_paths, batch_size=1)
    assert first.input_digest == paged.input_digest
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_codex_usage_revisions SET payload = payload WHERE revision_id = (SELECT revision_id FROM scheduler_codex_usage_active LIMIT 1)"
        )
        row = conn.execute(
            "SELECT revision_id, payload FROM scheduler_codex_usage_revisions LIMIT 1"
        ).fetchone()
        payload = json.loads(row[1])
        payload["coverage"] = "partial" if payload.get("coverage") == "complete" else "complete"
        conn.execute(
            "UPDATE scheduler_codex_usage_revisions SET payload = ? WHERE revision_id = ?",
            (json.dumps(payload), row[0]),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    changed = _preview(scheduler_paths)
    assert changed.input_digest != first.input_digest or changed.fitness == "conflict"
    del run_id


def test_f09_pending_and_publisher_debt_stay_unresolved(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 13,
                "output_tokens": 7,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 20,
            }
        ),
    )
    sdk_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Pending publisher"
    )
    _tick_until_kind(tick, store, sdk_id, "completed")
    _checkpoint(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        fact = conn.execute(
            "SELECT * FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'"
        ).fetchone()
        payload = UsageFactPayloadV1.model_validate_json(str(fact["fact_payload"]))
        updated = payload.model_copy(
            update={
                "settlement_status": "pending",
                "coverage": None,
                "diagnostic_codes": ("usage_reconciliation_pending",),
            }
        )
        dumped = updated.model_dump(mode="json")
        conn.execute(
            """
            UPDATE scheduler_usage_attempt_facts
            SET fact_payload = ?, payload_sha256 = ?, settlement_status = ?, coverage = ?,
                diagnostic_codes = ?
            WHERE logical_attempt_id = ?
            """,
            (
                json.dumps(dumped),
                canonical_sha256(dumped),
                "pending",
                None,
                json.dumps(["usage_reconciliation_pending"]),
                str(fact["logical_attempt_id"]),
            ),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    cursor = next(
        item for item in receipt.attempts if item.attempt_id == fact["logical_attempt_id"]
    )
    assert cursor.classification == "debt"
    assert cursor.original.total_tokens == 20
    assert receipt.summary.pending >= 1
    assert receipt.fit_to_publish is False
    del sdk_id


def test_f11_idle_zero_and_publisher_keys_are_exact(
    git_repo, scheduler_paths, monkeypatch, isolated_xdg, fake_clis, tmp_path
) -> None:
    zero = [
        {
            "input_tokens": 0,
            "output_tokens": 0,
            "cached_input_tokens": 0,
            "total_tokens": 0,
        }
    ]
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=zero, review_usage=B
    )
    idle = _submit(git_repo, scheduler_paths, prompt="idle inventory run")
    _checkpoint(scheduler_paths["db_path"])
    receipt = _preview(scheduler_paths, batch_size=100)
    assert idle in receipt.idle_run_ids
    implementer = next(
        item for item in receipt.attempts if item.run_id == run_id and item.role == "implementer"
    )
    assert implementer.corrected.total_tokens == 0
    assert implementer.classification == "known"
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    assert idle in text.stdout
    del isolated_xdg, fake_clis, tmp_path


def _schema22_preview(paths: dict[str, Path], **overrides: object):
    _checkpoint(paths["db_path"])
    _downgrade_to_schema_22(paths["db_path"])
    return _preview(paths, **overrides)


def _show_amount(value: int | None) -> str:
    return "unknown" if value is None else str(value)


def _amount_token(amount: dict[str, object]) -> str:
    return (
        f"total={_show_amount(amount['total_tokens'] if isinstance(amount['total_tokens'], int) else None)}"
        f"/in={_show_amount(amount['input_tokens'] if isinstance(amount['input_tokens'], int) else None)}"
        f"/out={_show_amount(amount['output_tokens'] if isinstance(amount['output_tokens'], int) else None)}"
        f"/cr={_show_amount(amount['cache_read'] if isinstance(amount['cache_read'], int) else None)}"
        f"/cw={_show_amount(amount['cache_write'] if isinstance(amount['cache_write'], int) else None)}"
    )


def _assert_text_json_parity(text: str, payload: dict[str, object]) -> None:
    summary = payload["summary"]
    assert isinstance(summary, dict)
    for key in (
        "original_known_total",
        "corrected_known_total",
        "excluded_total",
        "pending",
        "idle_runs",
        "publishers",
    ):
        value = summary[key]
        shown = "unknown" if value is None else str(value)
        assert f"{key}={shown}" in text
    diagnostics = payload.get("diagnostics") or []
    if diagnostics:
        assert "diagnostics=" + ",".join(diagnostics) in text
    exclusions = payload.get("exclusions") or []
    if exclusions:
        assert "exclusions=" + ",".join(exclusions) in text
    for role, total in summary.get("corrected_by_role") or []:
        assert f"{role}:{total}" in text
    for item in payload["attempts"]:
        assert item["attempt_id"] in text
        assert f"class={item['classification']}" in text
        assert f"project={item['project_name'] or '-'}" in text
        assert f"sequence={item['sequence_id'] or '-'}" in text
        assert f"publisher={item['publisher_attempt_id'] or '-'}" in text
        assert f"original={_amount_token(item['original'])}" in text
        assert f"observed={_amount_token(item['observed_cumulative'])}" in text
        assert f"corrected={_amount_token(item['corrected'])}" in text
        assert f"excluded={_amount_token(item['excluded'])}" in text
        assert f"missing={','.join(item['missing_evidence']) or '-'}" in text
        assert f"causes={','.join(item['exclusion_causes']) or '-'}" in text
        assert f"diagnostics={','.join(item['diagnostics']) or '-'}" in text
        if item["classification"] == "unverified_candidate":
            assert item["corrected"]["total_tokens"] is None
            assert "corrected=total=unknown" in text


def _known_total(receipt, *, role: str | None = None) -> int | None:
    total = None
    for item in receipt.attempts:
        if role is not None and item.role != role:
            continue
        if item.corrected.total_tokens is None:
            continue
        total = (
            item.corrected.total_tokens if total is None else total + item.corrected.total_tokens
        )
    return total


@pytest.mark.parametrize(
    ("role", "gap", "expected"),
    [("IMPLEMENTER", "GLOBAL_GAP", None), ("REVIEW", "FOREIGN_RESUME", 100)],
)
def test_f03_schema_22_r01_stdout_gap_matches_accepted_coverage(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, gap, expected
) -> None:
    run_r01_stdout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, gap)
    receipt = _schema22_preview(scheduler_paths, batch_size=100)
    role_name = "implementer" if role == "IMPLEMENTER" else "reviewer"
    values = [
        item.corrected.total_tokens
        for item in receipt.attempts
        if item.role == role_name and item.provider == "codex"
    ]
    if expected is None:
        assert all(value is None for value in values)
        assert any(
            item.classification == "unknown" for item in receipt.attempts if item.role == role_name
        )
    else:
        assert expected in values
        assert _known_total(receipt, role=role_name) == expected


def test_f03_reviewer_rollout_only_quota_schema_22(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "REVIEW", [33])
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "usage_limit")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    _run_until(_tick(git_repo, scheduler_paths), run, "waiting_codex_capacity")
    receipt = _schema22_preview(scheduler_paths, batch_size=100)
    reviewer = next(item for item in receipt.attempts if item.role == "reviewer")
    assert reviewer.corrected.total_tokens == 33


def test_f03_foreign_thread_and_independent_turns_without_new_scope(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=[[_IMPLEMENTER_USAGE, _CORRECTION_USAGE]],
        review_usage=[_REVIEW_USAGE],
    )
    receipt = _schema22_preview(scheduler_paths, batch_size=100)
    assert receipt.summary.corrected_known_total == 150
    implementer = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    )

    def drop_scope(payload: dict[str, object]) -> None:
        payload.pop("usage_counter_scope", None)

    _rewrite_stdout(scheduler_paths, implementer, drop_scope)
    independent = _preview(scheduler_paths, batch_size=100)
    item = next(row for row in independent.attempts if row.attempt_id == implementer["attempt_id"])
    assert item.corrected.total_tokens == 120

    def foreign_thread(text: str) -> str:
        lines = []
        for line in text.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                lines.append(line)
                continue
            if isinstance(event, dict) and (
                event.get("type") == "thread.started" or "thread_id" in event
            ):
                event["thread_id"] = "foreign-thread-id"
            lines.append(json.dumps(event) if isinstance(event, dict) else line)
        return "\n".join(lines) + "\n"

    _rewrite_events(scheduler_paths, implementer, foreign_thread)
    foreign = _preview(scheduler_paths, batch_size=100)
    foreign_item = next(
        row for row in foreign.attempts if row.attempt_id == implementer["attempt_id"]
    )
    assert foreign_item.corrected.total_tokens is None
    assert foreign_item.classification == "unknown"
    assert "codex_session_unverified" in foreign_item.diagnostics


@pytest.mark.parametrize(("unclosed", "expected"), [(False, 210), (True, 200)])
def test_f03_schema_22_failure_successor_matches_accepted_lineage(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, unclosed, expected
) -> None:
    run_f01_f02_failure_and_successor(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, unclosed
    )
    receipt = _schema22_preview(scheduler_paths, batch_size=100)
    assert _known_total(receipt, role="implementer") == expected


def test_f01_legacy_predecessor_reevaluates_selected_successor(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(CUMULATIVE))
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=CUMULATIVE,
        review_usage=B,
        review_sequence="findings,findings,no_findings",
        implementer_sequence="success,success,success",
    )
    _checkpoint(scheduler_paths["db_path"])
    implementers = [
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    ]
    assert len(implementers) == 3
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.row_factory = sqlite3.Row
        for row in implementers[:2]:
            conn.execute(
                "INSERT OR IGNORE INTO scheduler_codex_usage_legacy(attempt_id) VALUES (?)",
                (str(row["attempt_id"]),),
            )
            conn.execute(
                "DELETE FROM scheduler_codex_usage_active WHERE attempt_id = ?",
                (str(row["attempt_id"]),),
            )
        successor = str(implementers[2]["attempt_id"])
        active = conn.execute(
            """
            SELECT a.revision_id, r.payload, r.boundary_id
            FROM scheduler_codex_usage_active AS a
            JOIN scheduler_codex_usage_revisions AS r ON r.revision_id = a.revision_id
            WHERE a.attempt_id = ?
            """,
            (successor,),
        ).fetchone()
        revision = CodexRevision.model_validate_json(str(active["payload"]))
        gap = revision.model_copy(
            update={"contribution": None, "coverage": "unknown", "diagnostic": "codex_boundary_gap"}
        )
        gap_id = gap.digest()
        conn.execute(
            """
            INSERT OR REPLACE INTO scheduler_codex_usage_revisions(revision_id, boundary_id, payload)
            VALUES (?, ?, ?)
            """,
            (gap_id, str(active["boundary_id"]), gap.model_dump_json()),
        )
        conn.execute(
            "UPDATE scheduler_codex_usage_active SET revision_id = ? WHERE attempt_id = ?",
            (gap_id, successor),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        stored = conn.execute(
            "SELECT revision_id FROM scheduler_codex_usage_active WHERE attempt_id = ?",
            (successor,),
        ).fetchone()[0]
    receipt = _preview(scheduler_paths, batch_size=100)
    implementer_items = [
        item for item in receipt.attempts if item.run_id == run_id and item.role == "implementer"
    ]
    by_original = {
        item.original.total_tokens: item.corrected.total_tokens for item in implementer_items
    }
    assert by_original == {100: 100, 160: 60, 210: 50}
    assert _known_total(receipt, role="implementer") == 210
    successor_item = next(item for item in implementer_items if item.corrected.total_tokens == 50)
    assert successor_item.classification == "known"
    assert "codex_boundary_gap" not in successor_item.diagnostics
    assert "codex_boundary_gap" not in successor_item.exclusion_causes
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        after = conn.execute(
            "SELECT revision_id FROM scheduler_codex_usage_active WHERE attempt_id = ?",
            (successor,),
        ).fetchone()[0]
    assert after == stored


@pytest.mark.parametrize(
    ("mode", "expected", "conflict"), [("disjoint", 20, False), ("contradiction", 12, True)]
)
def test_f04_schema_facts_absent_r12_publications(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode, expected, conflict
) -> None:
    run_r12_r13_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    cursor = next(
        item
        for item in receipt.attempts
        if item.provider == "cursor" and item.role == "implementer"
    )
    assert cursor.corrected.total_tokens == expected
    if conflict:
        assert cursor.classification == "conflict"
        assert receipt.fitness == "conflict"
    else:
        assert cursor.classification == "partial"
        assert receipt.fitness != "conflict"


def test_f13_missing_publisher_observation_keeps_verified_twenty(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, True)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    removed = 0
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        publishers = list(
            conn.execute(
                """
                SELECT attempt.*
                FROM scheduler_attempts AS attempt
                JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
                WHERE effect.effect_kind = 'cursor.reconcile_sdk_run'
                """
            )
        )
    for publisher in publishers:
        run_root = run_artifact_root(artifacts, str(publisher["run_id"]))
        stdout = json.loads((run_root / str(publisher["stdout_artifact_path"])).read_text())
        for binding in stdout.get("usage_observations") or []:
            path = run_root / str(binding["path"])
            if path.is_file():
                path.unlink()
                removed += 1
        for path in artifacts.rglob("usage/revisions/*/*.json"):
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("publisher_attempt_id") == str(publisher["attempt_id"]):
                path.unlink()
                removed += 1
    assert removed >= 1
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    cursor = next(
        item
        for item in receipt.attempts
        if item.provider == "cursor" and item.corrected.total_tokens is not None
    )
    assert cursor.corrected.total_tokens == 20
    assert cursor.classification != "conflict"


def test_f13_missing_metadata_full_absence_and_digest_mismatch(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, True)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            SELECT attempt.*
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE effect.effect_kind = 'cursor.run_turn'
            """
        ).fetchone()
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    stdout = json.loads((run_root / str(cursor["stdout_artifact_path"])).read_text())
    metadata = run_root / str(stdout["metadata_path"])
    original_metadata = metadata.read_bytes()
    metadata.unlink()
    missing_metadata = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    kept = next(
        item for item in missing_metadata.attempts if item.attempt_id == cursor["attempt_id"]
    )
    assert kept.corrected.total_tokens == 20
    assert kept.classification != "conflict"
    metadata.write_bytes(original_metadata)
    os.chmod(metadata, 0o600)
    metadata.write_bytes(original_metadata + b"\n")
    os.chmod(metadata, 0o600)
    mismatched = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    conflicted = next(
        item for item in mismatched.attempts if item.attempt_id == cursor["attempt_id"]
    )
    assert conflicted.classification == "conflict"
    bare = tmp_path / "cursor-absent"
    bare.mkdir()
    shutil.copy2(db, bare / "engine.sqlite3")
    absent = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=bare / "engine.sqlite3",
        artifact_root=bare / "missing",
    )
    retained = next(
        item
        for item in absent.attempts
        if item.provider == "cursor" and item.corrected.total_tokens is not None
    )
    assert retained.corrected.total_tokens == 20
    del fake_clis


@pytest.mark.parametrize("stop", ["lost", "fence_insert"])
def test_f12_stopped_worker_preview_keeps_settled_uncertain(
    git_repo, scheduler_paths, monkeypatch, tmp_path, stop
) -> None:
    run_f04_stopped_worker_restart(git_repo, scheduler_paths, monkeypatch, tmp_path, stop)
    _checkpoint(scheduler_paths["db_path"])
    receipt = _preview(scheduler_paths, batch_size=100)
    assert _known_total(receipt, role="implementer") == 140
    assert receipt.fitness != "conflict"
    copy = tmp_path / "sqlite-only"
    copy.mkdir()
    shutil.copy2(scheduler_paths["db_path"], copy / "engine.sqlite3")
    kept = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=copy / "engine.sqlite3",
        artifact_root=tmp_path / "missing-artifacts",
    )
    assert _known_total(kept, role="implementer") == 140


def test_f11_per_turn_original_and_corrected_are_one_hundred_fifty(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=[[_IMPLEMENTER_USAGE, _CORRECTION_USAGE]],
        review_usage=[_REVIEW_USAGE],
    )
    _checkpoint(scheduler_paths["db_path"])
    receipt = _preview(scheduler_paths, batch_size=100)
    assert receipt.summary.original_known_total == 150
    assert receipt.summary.corrected_known_total == 150
    implementer = next(
        item for item in receipt.attempts if item.run_id == run_id and item.role == "implementer"
    )
    reviewer = next(
        item for item in receipt.attempts if item.run_id == run_id and item.role == "reviewer"
    )
    assert implementer.original.total_tokens == 120
    assert reviewer.original.total_tokens == 30
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    json_out = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    payload = json.loads(json_out.stdout)
    assert payload["summary"]["original_known_total"] == 150
    assert "original_known_total=150" in text.stdout
    assert "corrected_known_total=150" in text.stdout
    _assert_text_json_parity(text.stdout, payload)
    public = scheduler_usage(run_id, db_path=scheduler_paths["db_path"])
    assert public.direct.known_total_tokens == 150
    bare = scheduler_paths["artifact_root"].parent / "f11-bare"
    bare.mkdir()
    shutil.copy2(scheduler_paths["db_path"], bare / "engine.sqlite3")
    _downgrade_to_schema_22(bare / "engine.sqlite3")
    public_schema_22 = scheduler_usage(run_id, db_path=bare / "engine.sqlite3")
    assert public_schema_22.direct.known_total_tokens == 150
    absent = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=bare / "engine.sqlite3",
        artifact_root=bare / "missing-artifacts",
    )
    assert absent.summary.original_known_total == 150
    implementer_absent = next(
        item for item in absent.attempts if item.run_id == run_id and item.role == "implementer"
    )
    reviewer_absent = next(
        item for item in absent.attempts if item.run_id == run_id and item.role == "reviewer"
    )
    assert implementer_absent.original.total_tokens == 120
    assert reviewer_absent.original.total_tokens == 30
    assert implementer_absent.observed_cumulative.total_tokens is not None


def test_f05_checkpoint_digest_and_identity_are_authenticated(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    intact = _preview(scheduler_paths)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        payload, digest = conn.execute(
            "SELECT state_payload, state_payload_sha256 FROM scheduler_runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        state = json.loads(payload)
        state["context"]["project_name"] = "mutated-project"
        conn.execute(
            "UPDATE scheduler_runs SET state_payload = ? WHERE run_id = ?",
            (json.dumps(state), run_id),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert (
            conn.execute(
                "SELECT state_payload_sha256 FROM scheduler_runs WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            == digest
        )
    mutated = _preview(scheduler_paths)
    assert mutated.fit_to_publish is False
    assert mutated.fitness == "conflict"
    assert "run_checkpoint_corrupt" in mutated.diagnostics
    assert all(item.project_name != "mutated-project" for item in mutated.attempts)
    assert intact.input_digest != mutated.input_digest
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_runs SET state_payload = ?, state_payload_sha256 = ? WHERE run_id = ?",
            (payload, digest, run_id),
        )
        conn.commit()
        state = json.loads(payload)
        state["run_id"] = "run-ffffffffffffffff"
        identity_payload = json.dumps(state)
        conn.execute(
            "UPDATE scheduler_runs SET state_payload = ?, state_payload_sha256 = ? WHERE run_id = ?",
            (identity_payload, payload_sha256(identity_payload), run_id),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    identity = _preview(scheduler_paths)
    assert identity.fitness == "conflict"
    assert identity.fit_to_publish is False
    assert all(item.project_name is None for item in identity.attempts if item.run_id == run_id)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_runs SET state_payload = ? WHERE run_id = ?",
            ("{not-json", run_id),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    invalid = _preview(scheduler_paths)
    assert invalid.fitness == "conflict"
    assert invalid.fit_to_publish is False
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_runs SET state_payload = ?, state_payload_sha256 = ? WHERE run_id = ?",
            (payload, digest, run_id),
        )
        conn.commit()
        state = json.loads(payload)
        state.pop("run_id", None)
        missing_id = json.dumps(state)
        conn.execute(
            "UPDATE scheduler_runs SET state_payload = ?, state_payload_sha256 = ? WHERE run_id = ?",
            (missing_id, payload_sha256(missing_id), run_id),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    missing = _preview(scheduler_paths)
    assert missing.fitness == "conflict"
    assert missing.fit_to_publish is False
    assert all(item.project_name is None for item in missing.attempts if item.run_id == run_id)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        null_payload = "null"
        conn.execute(
            "UPDATE scheduler_runs SET state_payload = ?, state_payload_sha256 = ? WHERE run_id = ?",
            (null_payload, payload_sha256(null_payload), run_id),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    null_checkpoint = _preview(scheduler_paths)
    assert null_checkpoint.fitness == "conflict"
    assert null_checkpoint.fit_to_publish is False


def test_f07_launch_digest_and_oversized_source_invalidate_fingerprints(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    run_id, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    _checkpoint(scheduler_paths["db_path"])
    intact = _preview(scheduler_paths)
    implementer = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    )
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_attempts SET launch_intent_sha256 = ? WHERE attempt_id = ?",
            ("ab" * 32, str(implementer["attempt_id"])),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    changed = _preview(scheduler_paths)
    assert changed.input_digest != intact.input_digest
    source = next(run_artifact_root(scheduler_paths["artifact_root"], run_id).rglob("*.jsonl"))
    source.write_bytes(b"x" * (9 * 1024 * 1024))
    os.chmod(source, 0o600)
    oversized = _preview(scheduler_paths)
    assert oversized.inventory_complete is False
    assert oversized.fit_to_publish is False
    assert oversized.fitness == "blocked"
    assert oversized.input_digest != changed.input_digest
    assert oversized.proposal_digest != changed.proposal_digest
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_attempts SET completion_fence_id = ? WHERE attempt_id = ?",
            ("fence-changed", str(implementer["attempt_id"])),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    fence = _preview(scheduler_paths)
    assert fence.input_digest != oversized.input_digest
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_attempts SET completion_envelope_sha256 = ? WHERE attempt_id = ?",
            ("cd" * 32, str(implementer["attempt_id"])),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    envelope = _preview(scheduler_paths)
    assert envelope.input_digest != fence.input_digest


def test_f14_truncated_inventory_does_not_mark_unvisited_runs_idle(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    first, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    prompt = (FIXTURE_REPO / "docs/plans/prompt_sample-plan.txt").read_text(encoding="utf-8")
    with patch("sys.stdin", StringIO(prompt)):
        second = submit_run(
            SubmitOptions(
                short_name="Second completed",
                repo_path=git_repo,
                plan_path=Path("docs/plans/sample-plan.md"),
                prompt_source_path=Path("docs/plans/prompt_sample-plan.txt"),
                implementer_provider="codex",
                implementer_model="gpt-5.5",
                implementer_reasoning_effort="xhigh",
                codex_review_model="gpt-6.1-sol",
                codex_review_reasoning_effort="high",
                max_review_iterations=3,
                db_path=scheduler_paths["db_path"],
                artifact_root=scheduler_paths["artifact_root"],
                resubmission_id="31a30000-0000-4000-8000-000000000041",
            )
        ).run_id
    start_run(second, db_path=scheduler_paths["db_path"])
    _run_until(_tick(git_repo, scheduler_paths), second, "completed")
    idle = _submit(git_repo, scheduler_paths, prompt="idle truncated run")
    _checkpoint(scheduler_paths["db_path"])
    truncated = _preview(scheduler_paths, max_attempts=1)
    assert truncated.inventory_complete is False
    assert truncated.fit_to_publish is False
    assert second not in truncated.idle_run_ids
    assert first not in truncated.idle_run_ids
    assert idle in truncated.idle_run_ids
    full = _preview(scheduler_paths, batch_size=100)
    assert idle in full.idle_run_ids
    assert first not in full.idle_run_ids
    assert second not in full.idle_run_ids


def test_f06_oversized_publisher_metadata_blocks_publication(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, True)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        publisher = conn.execute(
            """
            SELECT attempt.*
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE effect.effect_kind = 'cursor.reconcile_sdk_run'
            ORDER BY attempt.rowid DESC LIMIT 1
            """
        ).fetchone()
    assert publisher is not None
    run_root = run_artifact_root(artifacts, str(publisher["run_id"]))
    stdout = json.loads((run_root / str(publisher["stdout_artifact_path"])).read_text())
    metadata = run_root / str(stdout["metadata_path"])
    metadata.write_bytes(b"x" * (9 * 1024 * 1024))
    os.chmod(metadata, 0o600)
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    assert receipt.inventory_complete is False
    assert receipt.fit_to_publish is False
    assert receipt.fitness == "blocked"
    del fake_clis


def test_f11_cumulative_originals_stay_separate_from_corrected_deltas(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(CUMULATIVE))
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=CUMULATIVE,
        review_usage=B,
        review_sequence="findings,findings,no_findings",
        implementer_sequence="success,success,success",
    )
    _checkpoint(scheduler_paths["db_path"])
    receipt = _preview(scheduler_paths, batch_size=100)
    implementer = [
        item for item in receipt.attempts if item.run_id == run_id and item.role == "implementer"
    ]
    originals = sorted(item.original.total_tokens or 0 for item in implementer)
    observed = sorted(item.observed_cumulative.total_tokens or 0 for item in implementer)
    corrected = sorted(item.corrected.total_tokens or 0 for item in implementer)
    assert originals == [100, 160, 210]
    assert observed == [100, 160, 210]
    assert corrected == [50, 60, 100]
    reviewer = [
        item.original.total_tokens
        for item in receipt.attempts
        if item.run_id == run_id and item.role == "reviewer"
    ]
    assert reviewer == [30, 30, 30]
    assert receipt.summary.original_known_total == 560
    assert receipt.summary.corrected_known_total == 240
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    json_out = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    _assert_text_json_parity(text.stdout, json.loads(json_out.stdout))


def test_f04_overlap_late_replay_and_invalid_evidence(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_r12_r13_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, "overlap")
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    overlap = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    cursor = next(
        item
        for item in overlap.attempts
        if item.provider == "cursor" and item.role == "implementer"
    )
    assert cursor.corrected.total_tokens == 20
    assert cursor.classification != "conflict"


def test_f04_late_twelve_to_twenty_replay_counts_once(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, True)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    known = [
        item.corrected.total_tokens
        for item in receipt.attempts
        if item.provider == "cursor" and item.corrected.total_tokens is not None
    ]
    assert known == [20]


def test_f04_invalid_cursor_evidence_is_sanitized(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 13,
                "output_tokens": 7,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 20,
            }
        ),
    )
    sdk_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Invalid cursor preview"
    )
    _tick_until_kind(tick, store, sdk_id, "completed")
    _checkpoint(db)
    cursor_row = next(
        row for row in _attempt_rows(db, sdk_id) if str(row["effect_kind"]) == "cursor.run_turn"
    )
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    run_root = run_artifact_root(artifacts, sdk_id)
    stdout = json.loads((run_root / str(cursor_row["stdout_artifact_path"])).read_text())
    metadata = run_root / str(stdout["metadata_path"])
    payload = json.loads(metadata.read_text(encoding="utf-8"))
    payload["usage"] = {"input_tokens": "nope", "secret": "cursor-secret-canary"}
    metadata.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(metadata, 0o600)
    digest = hashlib.sha256(metadata.read_bytes()).hexdigest()

    def bind(outcome: dict[str, object]) -> None:
        outcome["metadata_sha256"] = digest
        outcome.pop("usage", None)

    _rewrite_stdout({"db_path": db, "artifact_root": artifacts}, cursor_row, bind)
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    item = next(row for row in receipt.attempts if row.attempt_id == cursor_row["attempt_id"])
    assert item.corrected.total_tokens is None
    assert item.classification == "unknown"
    assert "invalid_cursor_usage_evidence" in item.diagnostics
    blob = json.dumps(receipt.model_dump(mode="json"))
    assert "cursor-secret-canary" not in blob
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    json_out = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    _assert_text_json_parity(text.stdout, json.loads(json_out.stdout))
    assert "cursor-secret-canary" not in text.stdout


def test_f11_cli_candidate_text_json_parity_without_total(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 13,
                "output_tokens": 7,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 20,
            }
        ),
    )
    sdk_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="CLI parity preview"
    )
    _tick_until_kind(tick, store, sdk_id, "completed")
    _checkpoint(db)
    cursor = next(
        row for row in _attempt_rows(db, sdk_id) if str(row["effect_kind"]) == "cursor.run_turn"
    )
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE run_id = ?", (sdk_id,))
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE run_id = ?", (sdk_id,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def cli_usage(payload: dict[str, object]) -> None:
        payload["usage"] = {
            "inputTokens": 11,
            "outputTokens": 7,
            "cacheReadTokens": 3,
            "cacheWriteTokens": 2,
        }
        payload["runtime"] = "cli"

    _rewrite_stdout({"db_path": db, "artifact_root": artifacts}, cursor, cli_usage)
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    json_out = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    payload = json.loads(json_out.stdout)
    item = next(row for row in payload["attempts"] if row["attempt_id"] == cursor["attempt_id"])
    assert item["classification"] == "unverified_candidate"
    assert item["corrected"]["total_tokens"] is None
    assert item["observed_cumulative"]["input_tokens"] == 11
    _assert_text_json_parity(text.stdout, payload)


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
@pytest.mark.parametrize("case", ["categories", "zero", "missing", "conflict"])
def test_f03_historical_rollout_endpoints_match_accepted_attribution(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, case
) -> None:
    run_r01_r14_r19_endpoints(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role, case
    )
    _checkpoint(scheduler_paths["db_path"])
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    receipt = _preview(scheduler_paths, batch_size=100)
    key = "implementer" if role == "IMPLEMENTER" else "reviewer"
    items = [item for item in receipt.attempts if item.role == key and item.provider == "codex"]
    if case == "conflict":
        assert any(item.corrected.total_tokens is None for item in items)
        return
    caches = [
        item.corrected.cache_read for item in items if item.corrected.total_tokens is not None
    ]
    if case == "categories":
        assert 25 in caches
        assert 10 in caches
    elif case == "zero":
        assert caches
        assert all(value == 0 for value in caches)
    elif case == "missing":
        assert any(item.corrected.cache_read is None for item in items)


def test_f03_mixed_scope_stdout_keeps_valid_rollout_unattributed(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=[{"input_tokens": 100, "output_tokens": 0, "total_tokens": 100}],
        review_usage=B,
    )
    _checkpoint(scheduler_paths["db_path"])
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'codex'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'codex'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    implementer = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    )
    stdout = json.loads(
        (
            run_artifact_root(scheduler_paths["artifact_root"], run_id)
            / str(implementer["stdout_artifact_path"])
        ).read_text()
    )
    assert isinstance(stdout.get("usage_rollout"), dict)

    def mixed(payload: dict[str, object]) -> None:
        payload["usage_counter_scope"] = "mixed"

    _rewrite_stdout(scheduler_paths, implementer, mixed)
    receipt = _preview(scheduler_paths)
    item = next(row for row in receipt.attempts if row.attempt_id == implementer["attempt_id"])
    assert item.corrected.total_tokens is None
    assert item.classification in {"unknown", "unverified_candidate"}
    assert "codex_scope_unverified" in item.diagnostics


@pytest.mark.parametrize(
    "case",
    ["under", "mismatch", "under_deadline", "later_abort_deadline", "compatible"],
)
@pytest.mark.parametrize("facts", [True, False])
def test_f04_mixed_publications_preview_keeps_established_conflict(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, case, facts
) -> None:
    run_r09_r13_mixed_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, case)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    if not facts:
        with sqlite3.connect(db) as conn:
            conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
            conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    cursor = next(
        item
        for item in receipt.attempts
        if item.provider == "cursor" and item.effect_kind == "cursor.run_turn"
    )
    if case == "compatible":
        assert cursor.corrected.total_tokens == 20
        assert cursor.classification != "conflict"
    else:
        assert cursor.corrected.total_tokens == 12
        assert cursor.classification == "conflict"
        assert "conflicting_cursor_usage_evidence" in cursor.diagnostics
        assert receipt.fitness == "conflict"


def test_f04_inline_usage_cannot_override_authenticated_metadata(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 13,
                "output_tokens": 7,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 20,
            }
        ),
    )
    run_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Inline conflict"
    )
    _tick_until_kind(tick, store, run_id, "completed")
    _checkpoint(db)
    cursor = next(
        row for row in _attempt_rows(db, run_id) if str(row["effect_kind"]) == "cursor.run_turn"
    )

    def inline_ninety_nine(payload: dict[str, object]) -> None:
        payload["usage"] = {
            "input_tokens": 90,
            "output_tokens": 9,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "total_tokens": 99,
        }

    _rewrite_stdout({"db_path": db, "artifact_root": artifacts}, cursor, inline_ninety_nine)
    with_facts = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    fact_item = next(
        item for item in with_facts.attempts if item.attempt_id == cursor["attempt_id"]
    )
    assert fact_item.classification == "conflict"
    assert fact_item.corrected.total_tokens != 99
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    bare = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    bare_item = next(item for item in bare.attempts if item.attempt_id == cursor["attempt_id"])
    assert bare_item.classification == "conflict"
    assert bare_item.corrected.total_tokens != 99
    assert bare_item.original.total_tokens == 20


@pytest.mark.parametrize("late", [False, True])
def test_f05_cursor_binding_sha256_is_authenticated(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE scheduler_usage_attempt_facts SET binding_sha256 = ? WHERE provider = 'cursor'",
            ("ab" * 32,),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    cursor = next(
        item
        for item in receipt.attempts
        if item.provider == "cursor" and item.effect_kind == "cursor.run_turn"
    )
    assert cursor.classification == "conflict"
    assert receipt.fitness == "conflict"
    assert receipt.fit_to_publish is False


def test_f11_s02_original_stays_one_hundred_fifty_without_artifacts(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    run_s02_multiple_codex_turns(git_repo, scheduler_paths, monkeypatch)
    _checkpoint(scheduler_paths["db_path"])
    copy = tmp_path / "s02-schema22"
    copy.mkdir()
    shutil.copy2(scheduler_paths["db_path"], copy / "engine.sqlite3")
    _downgrade_to_schema_22(copy / "engine.sqlite3")
    public = scheduler_usage(
        next(iter(_run_ids(copy / "engine.sqlite3"))),
        db_path=copy / "engine.sqlite3",
    )
    assert public.direct.known_total_tokens == 150
    present = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=copy / "engine.sqlite3",
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert present.summary.original_known_total == 150
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=copy / "engine.sqlite3",
        artifact_root=copy / "missing-artifacts",
    )
    assert receipt.summary.original_known_total == 150
    implementer = next(item for item in receipt.attempts if item.role == "implementer")
    reviewer = next(item for item in receipt.attempts if item.role == "reviewer")
    assert implementer.original.total_tokens == 120
    assert reviewer.original.total_tokens == 30
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    json_out = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    payload = json.loads(json_out.stdout)
    _assert_text_json_parity(text.stdout, payload)
    assert payload["summary"]["original_known_total"] == 150
    assert "original_known_total=150" in text.stdout


def _run_ids(database: Path) -> tuple[str, ...]:
    with sqlite3.connect(database) as conn:
        return tuple(str(row[0]) for row in conn.execute("SELECT run_id FROM scheduler_runs"))


@pytest.mark.parametrize("publisher", [False, True])
def test_f12_envelope_status_mismatch_is_not_stopped_worker(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, publisher
) -> None:
    late = bool(publisher)
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    kind = "cursor.reconcile_sdk_run" if publisher else "cursor.run_turn"
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT attempt.attempt_id, fact.fact_payload, fact.payload_sha256, fact.binding_kind
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            JOIN scheduler_usage_attempt_facts AS fact
              ON fact.logical_attempt_id = attempt.attempt_id
            WHERE effect.effect_kind = ?
            """,
            (kind if not publisher else "cursor.run_turn",),
        ).fetchone()
        if publisher:
            publisher_row = conn.execute(
                """
                SELECT attempt.attempt_id
                FROM scheduler_attempts AS attempt
                JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
                WHERE effect.effect_kind = 'cursor.reconcile_sdk_run'
                """
            ).fetchone()
            assert publisher_row is not None
        conn.execute(
            "UPDATE scheduler_attempts SET status = 'cancelled' WHERE attempt_id = ?",
            (str(row["attempt_id"]),),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        assert str(row["binding_kind"]) == "completion_envelope"
        payload = UsageFactPayloadV1.model_validate_json(str(row["fact_payload"]))
        assert canonical_sha256(payload.model_dump(mode="json")) == str(row["payload_sha256"])
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    cursor = next(
        item
        for item in receipt.attempts
        if item.provider == "cursor" and item.effect_kind == "cursor.run_turn"
    )
    assert cursor.classification == "conflict"
    assert receipt.fitness == "conflict"


def test_f13_direct_journal_absence_and_observation_bytes(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, False)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    cursor = next(
        row
        for row in _attempt_rows(db, next(iter(_run_ids(db))))
        if str(row["effect_kind"]) == "cursor.run_turn"
    )
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    stdout = json.loads((run_root / str(cursor["stdout_artifact_path"])).read_text())
    journal = run_root / str(stdout["journal_path"])
    original_journal = journal.read_bytes()
    journal.unlink()
    kept = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    kept_item = next(item for item in kept.attempts if item.attempt_id == cursor["attempt_id"])
    assert kept_item.corrected.total_tokens == 20
    assert kept_item.classification != "conflict"
    journal.write_bytes(original_journal)
    os.chmod(journal, 0o600)
    bindings = stdout.get("usage_observations") or []
    observation = None
    if isinstance(bindings, list) and bindings and isinstance(bindings[0], dict):
        observation = run_root / str(bindings[0]["path"])
    if observation is None or not observation.is_file():
        with sqlite3.connect(db) as conn:
            observation_id = conn.execute(
                """
                SELECT observation_id FROM scheduler_usage_observations
                WHERE logical_attempt_id = ?
                """,
                (str(cursor["attempt_id"]),),
            ).fetchone()[0]
        observation = (
            run_root / "usage" / "observations" / observation_id[:2] / f"{observation_id}.json"
        )
    original_observation = observation.read_bytes()
    observation.write_bytes(original_observation + b"\n")
    os.chmod(observation, 0o600)
    mutated = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    mutated_item = next(
        item for item in mutated.attempts if item.attempt_id == cursor["attempt_id"]
    )
    assert mutated_item.classification == "conflict"
    assert mutated.fit_to_publish is False
    assert mutated.fitness == "conflict"
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    bare = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    bare_item = next(item for item in bare.attempts if item.attempt_id == cursor["attempt_id"])
    assert bare_item.classification == "conflict"
    assert bare.fit_to_publish is False
    observation.write_bytes(original_observation)
    os.chmod(observation, 0o600)


def _cursor_implementer(receipt):
    return next(
        item
        for item in receipt.attempts
        if item.provider == "cursor" and item.effect_kind == "cursor.run_turn"
    )


def test_f04_rejected_direct_sdk_usage_stays_unknown(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    del fake_clis
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([{"input_tokens": 25, "cached_input_tokens": 5, "output_tokens": 5}]),
    )
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(
            {
                "input_tokens": 13,
                "output_tokens": 7,
                "cache_read_tokens": 0,
                "cache_write_tokens": 0,
                "total_tokens": 20,
                "reasoning_tokens": "unknown",
            }
        ),
    )
    monkeypatch.setenv("FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON", "[]")
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Rejected SDK preview"
    )
    _tick_until_kind(tick, store, run, "completed", limit=160)
    _checkpoint(db)
    public = scheduler_usage(run, db_path=db, artifact_root=root)
    cursor_public = next(item for item in public.direct.breakdowns if item.provider == "cursor")
    assert cursor_public.known_total_tokens is None
    facts = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=root,
    )
    item = _cursor_implementer(facts)
    assert item.corrected.total_tokens is None
    assert item.classification == "unknown"
    assert "invalid_cursor_usage_evidence" in item.diagnostics
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    bare = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=root,
    )
    bare_item = _cursor_implementer(bare)
    assert bare_item.corrected.total_tokens is None
    assert bare_item.classification == "unknown"
    assert "invalid_cursor_usage_evidence" in bare_item.diagnostics


def test_f04_named_sdk_event_fixtures_through_preview(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_r18_r22_r24_sdk_events(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, "direct", "decrease"
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    decrease = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    decrease_item = _cursor_implementer(decrease)
    public = scheduler_usage(next(iter(_run_ids(db))), db_path=db)
    cursor_public = next(item for item in public.direct.breakdowns if item.provider == "cursor")
    assert cursor_public.known_total_tokens == 20
    assert cursor_public.coverage == "partial"
    assert decrease_item.corrected.total_tokens == 20
    assert decrease_item.classification == "conflict"
    assert "conflicting_cursor_usage_evidence" in decrease_item.diagnostics
    assert decrease.fitness == "conflict"
    bare_db = tmp_path / "bare-decrease"
    bare_db.mkdir()
    shutil.copy2(db, bare_db / "engine.sqlite3")
    with sqlite3.connect(bare_db / "engine.sqlite3") as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    bare = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=bare_db / "engine.sqlite3",
        artifact_root=artifacts,
    )
    bare_item = _cursor_implementer(bare)
    assert bare_item.corrected.total_tokens == 20
    assert bare_item.classification == "conflict"
    assert "conflicting_cursor_usage_evidence" in bare_item.diagnostics


@pytest.mark.parametrize("lost", [False])
def test_f04_r17_invalid_event_preview_keeps_partial(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost
) -> None:
    run_r17_first_total(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, "invalid_event"
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    item = _cursor_implementer(receipt)
    assert item.corrected.total_tokens == 20
    assert item.classification == "partial"
    assert "invalid_cursor_usage_evidence" in item.diagnostics
    bare_db = tmp_path / "bare-invalid"
    bare_db.mkdir()
    shutil.copy2(db, bare_db / "engine.sqlite3")
    with sqlite3.connect(bare_db / "engine.sqlite3") as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    bare = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=bare_db / "engine.sqlite3",
        artifact_root=artifacts,
    )
    bare_item = _cursor_implementer(bare)
    assert bare_item.corrected.total_tokens == 20
    assert bare_item.classification == "partial"
    assert "invalid_cursor_usage_evidence" in bare_item.diagnostics


@pytest.mark.parametrize("case", ["malformed_only"])
def test_f04_r28_sanitized_stream_rejection_preview(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, case
) -> None:
    run_r28_sanitized_stream_rejection(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, False, True, case
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    item = _cursor_implementer(receipt)
    assert item.corrected.total_tokens is None
    assert item.classification == "unknown"
    assert "invalid_cursor_usage_evidence" in item.diagnostics


@pytest.mark.parametrize(
    ("mode", "expected", "coverage"),
    [
        ("disjoint", 20, "partial"),
        ("multi", 20, "partial"),
        ("zero_event", 12, "partial"),
        ("overlap", 20, "partial"),
        ("promotion", 20, "partial"),
    ],
)
def test_f16_committed_cursor_union_preview(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode, expected, coverage
) -> None:
    run_r12_r13_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    public = scheduler_usage(next(iter(_run_ids(db))), db_path=db, artifact_root=artifacts)
    cursor_public = next(item for item in public.direct.breakdowns if item.provider == "cursor")
    facts = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    item = _cursor_implementer(facts)
    assert item.corrected.total_tokens == expected
    assert item.classification != "conflict"
    assert facts.fitness != "conflict"
    if cursor_public.coverage == "complete":
        assert item.classification == "known"
    elif cursor_public.coverage == "partial":
        assert item.classification == "partial"
    sqlite_only = tmp_path / f"sqlite-{mode}"
    sqlite_only.mkdir()
    shutil.copy2(db, sqlite_only / "engine.sqlite3")
    sqlite_receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=sqlite_only / "engine.sqlite3",
        artifact_root=sqlite_only / "missing",
    )
    sqlite_item = _cursor_implementer(sqlite_receipt)
    assert sqlite_item.corrected.total_tokens == expected
    assert sqlite_item.classification != "conflict"
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    bare = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    bare_item = _cursor_implementer(bare)
    assert bare_item.corrected.total_tokens == expected
    assert bare_item.classification != "conflict"
    replay = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    assert _cursor_implementer(replay).corrected.total_tokens == expected
    del coverage


@pytest.mark.parametrize("overlap", [False, True])
def test_f16_r26_rebuild_preview_keeps_twenty(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, overlap
) -> None:
    run_r26_rebuild_revisions(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, overlap)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    item = _cursor_implementer(receipt)
    assert item.corrected.total_tokens == 20
    assert item.classification != "conflict"
    rebuilt = tmp_path / "rebuild.db"
    _checkpoint(rebuilt)
    final = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=rebuilt,
        artifact_root=artifacts,
    )
    final_item = _cursor_implementer(final)
    assert final_item.corrected.total_tokens == 30
    assert final_item.classification != "conflict"
    assert final.fitness != "conflict"
    sqlite_only = tmp_path / f"sqlite-r26-{overlap}"
    sqlite_only.mkdir()
    shutil.copy2(rebuilt, sqlite_only / "engine.sqlite3")
    sqlite_receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=sqlite_only / "engine.sqlite3",
        artifact_root=sqlite_only / "missing",
    )
    sqlite_item = _cursor_implementer(sqlite_receipt)
    assert sqlite_item.corrected.total_tokens == 30
    assert sqlite_item.classification != "conflict"
    bare = tmp_path / f"bare-r26-{overlap}"
    bare.mkdir()
    shutil.copy2(rebuilt, bare / "engine.sqlite3")
    with sqlite3.connect(bare / "engine.sqlite3") as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    bare_receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=bare / "engine.sqlite3",
        artifact_root=artifacts,
    )
    bare_item = _cursor_implementer(bare_receipt)
    assert bare_item.corrected.total_tokens == 30
    assert bare_item.classification != "conflict"


def test_f05_reconciled_observation_and_schema22_fact_bindings(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, True)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    baseline = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    assert _cursor_implementer(baseline).corrected.total_tokens == 20
    baseline_db = tmp_path / "baseline-late.sqlite3"
    shutil.copy2(db, baseline_db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        reconciled = conn.execute(
            """
            SELECT observation_id FROM scheduler_usage_observations
            WHERE provider = 'cursor' AND publisher_attempt_id != logical_attempt_id
            """
        ).fetchone()
        assert reconciled is not None
        conn.execute(
            "UPDATE scheduler_usage_observations SET binding_sha256 = ? WHERE observation_id = ?",
            ("cd" * 32, reconciled["observation_id"]),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    observed = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    assert _cursor_implementer(observed).classification == "conflict"
    assert observed.fitness == "conflict"
    assert observed.fit_to_publish is False
    assert observed.input_digest != baseline.input_digest or (
        observed.proposal_digest != baseline.proposal_digest
    )
    copy = tmp_path / "schema22-binding"
    copy.mkdir()
    shutil.copy2(baseline_db, copy / "engine.sqlite3")
    ok_copy = tmp_path / "schema22-ok"
    ok_copy.mkdir()
    shutil.copy2(baseline_db, ok_copy / "engine.sqlite3")
    _downgrade_to_schema_22(ok_copy / "engine.sqlite3")
    _downgrade_to_schema_22(copy / "engine.sqlite3")
    with sqlite3.connect(copy / "engine.sqlite3") as conn:
        conn.execute(
            "UPDATE scheduler_usage_attempt_facts SET binding_sha256 = ? WHERE provider = 'cursor'",
            ("ef" * 32,),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    schema22_ok = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=ok_copy / "engine.sqlite3",
        artifact_root=artifacts,
    )
    schema22 = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=copy / "engine.sqlite3",
        artifact_root=artifacts,
    )
    assert _cursor_implementer(schema22).classification == "conflict"
    assert schema22.fitness == "conflict"
    assert schema22.fit_to_publish is False
    assert schema22.input_digest != schema22_ok.input_digest or (
        schema22.proposal_digest != schema22_ok.proposal_digest
    )


@pytest.mark.parametrize("resume", [False, True])
def test_f17_no_session_quota_preview_matches_modern(
    git_repo, scheduler_paths, monkeypatch, tmp_path, resume
) -> None:
    run_quota_retry(resume, git_repo, scheduler_paths, monkeypatch)
    _checkpoint(scheduler_paths["db_path"])
    run_id = next(iter(_run_ids(scheduler_paths["db_path"])))
    modern = scheduler_usage(run_id, **scheduler_paths).direct.known_total_tokens
    assert modern == (320 if resume else 260)
    copy = tmp_path / f"quota-{resume}"
    copy.mkdir()
    shutil.copy2(scheduler_paths["db_path"], copy / "engine.sqlite3")
    _downgrade_to_schema_22(copy / "engine.sqlite3")
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=copy / "engine.sqlite3",
        artifact_root=scheduler_paths["artifact_root"],
    )
    known = sum(
        item.corrected.total_tokens or 0
        for item in receipt.attempts
        if item.corrected.total_tokens is not None
    )
    assert known == modern
    implementer = [
        item.corrected.total_tokens
        for item in receipt.attempts
        if item.role == "implementer" and item.corrected.total_tokens is not None
    ]
    assert 100 in implementer
    if resume:
        assert 60 in implementer


def test_f13_reconciled_source_journal_absence_keeps_twenty(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, True)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    cursor = next(
        row
        for row in _attempt_rows(db, next(iter(_run_ids(db))))
        if str(row["effect_kind"]) == "cursor.run_turn"
    )
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    stdout = json.loads((run_root / str(cursor["stdout_artifact_path"])).read_text())
    journal = run_root / str(stdout["journal_path"])
    original = journal.read_bytes()
    journal.unlink()
    kept = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    item = next(row for row in kept.attempts if row.attempt_id == cursor["attempt_id"])
    assert item.corrected.total_tokens == 20
    assert item.classification != "conflict"
    assert "usage_source_absent_kept_verified" in item.diagnostics
    assert "cursor_identity_mismatch" not in item.diagnostics
    journal.write_bytes(original + b"\n")
    os.chmod(journal, 0o600)
    altered = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=db,
        artifact_root=artifacts,
    )
    altered_item = next(row for row in altered.attempts if row.attempt_id == cursor["attempt_id"])
    assert altered_item.classification == "conflict"


def test_f11_single_attempt_cumulative_original_is_two_hundred_ninety(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=[[CUMULATIVE[0], CUMULATIVE[1]]],
        review_usage=B,
    )
    _checkpoint(scheduler_paths["db_path"])
    public = scheduler_usage(run_id, **scheduler_paths)
    assert public.direct.known_total_tokens == 190
    copy = tmp_path / "cumul-schema22"
    copy.mkdir()
    shutil.copy2(scheduler_paths["db_path"], copy / "engine.sqlite3")
    _downgrade_to_schema_22(copy / "engine.sqlite3")
    historical = scheduler_usage(run_id, db_path=copy / "engine.sqlite3")
    assert historical.direct.known_total_tokens == 290
    present = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=copy / "engine.sqlite3",
        artifact_root=scheduler_paths["artifact_root"],
    )
    absent = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=copy / "engine.sqlite3",
        artifact_root=copy / "missing-artifacts",
    )
    assert present.summary.original_known_total == 290
    assert absent.summary.original_known_total == 290
    implementer = next(item for item in present.attempts if item.role == "implementer")
    assert implementer.original.total_tokens == 260
    assert implementer.observed_cumulative.total_tokens == 160
    assert present.summary.corrected_known_total == 190
    assert "codex_historical_cumulative_overlap" in implementer.exclusion_causes
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    json_out = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    payload = json.loads(json_out.stdout)
    _assert_text_json_parity(text.stdout, payload)
    assert payload["summary"]["original_known_total"] == 290
    assert payload["summary"]["corrected_known_total"] == 190
    assert "original_known_total=290" in text.stdout
    assert "corrected_known_total=190" in text.stdout


def test_f14_small_attempt_limit_does_not_load_every_attempt(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SESSION_ID", "019def00-0000-0000-0000-0000000000c1")
    first, _ = _complete_codex(
        git_repo, scheduler_paths, monkeypatch, implementer_usage=A, review_usage=B
    )
    prompt = (FIXTURE_REPO / "docs/plans/prompt_sample-plan.txt").read_text(encoding="utf-8")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(A))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON", json.dumps(B))
    monkeypatch.setattr(
        "ai_dev_loop.scheduler.application.submission.utc_now",
        lambda: datetime(2020, 1, 1, tzinfo=UTC),
    )
    with patch("sys.stdin", StringIO(prompt)):
        reused = submit_run(
            SubmitOptions(
                short_name="Bounded claims",
                repo_path=git_repo,
                plan_path=Path("docs/plans/sample-plan.md"),
                prompt_source_path=Path("docs/plans/prompt_sample-plan.txt"),
                implementer_provider="codex",
                implementer_model="gpt-5.5",
                implementer_reasoning_effort="xhigh",
                codex_review_model="gpt-5.6-sol",
                codex_review_reasoning_effort="high",
                max_review_iterations=3,
                db_path=scheduler_paths["db_path"],
                artifact_root=scheduler_paths["artifact_root"],
                resubmission_id="31a30000-0000-4000-8000-000000000051",
            )
        ).run_id
    monkeypatch.setattr(
        "ai_dev_loop.scheduler.application.submission.utc_now",
        utc_now,
    )
    start_run(reused, db_path=scheduler_paths["db_path"])
    _run_until(_tick(git_repo, scheduler_paths), reused, "completed")
    _checkpoint(scheduler_paths["db_path"])
    unbounded: list[str] = []
    identity_sql: list[str] = []
    original_connect = sqlite3.connect

    def connect(*args, **kwargs):
        conn = original_connect(*args, **kwargs)

        def trace(sql: str) -> None:
            text = " ".join(str(sql).split())
            if (
                "FROM scheduler_attempts" in text
                and "WHERE" not in text
                and "LIMIT" not in text
                and "COUNT(" not in text
            ):
                unbounded.append(text)
            if "scheduler_codex_usage_identities" in text:
                identity_sql.append(text)
                bounded = (
                    "session_key IN" in text or "attempt_id =" in text or "attempt_id IN" in text
                )
                if "WHERE" not in text or not bounded:
                    unbounded.append(text)

        conn.set_trace_callback(trace)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    truncated = _preview(scheduler_paths, max_attempts=1)
    monkeypatch.setattr(sqlite3, "connect", original_connect)
    assert unbounded == []
    assert identity_sql
    assert all(
        "session_key IN" in sql or "attempt_id =" in sql or "attempt_id IN" in sql
        for sql in identity_sql
    )
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        identity_rows = conn.execute(
            "SELECT COUNT(*) FROM scheduler_codex_usage_identities"
        ).fetchone()[0]
        attempt_rows = conn.execute("SELECT COUNT(*) FROM scheduler_attempts").fetchone()[0]
    assert identity_rows >= 2
    assert attempt_rows > 1
    assert truncated.inventory_complete is False
    assert truncated.fit_to_publish is False
    assert len(truncated.attempts) == 1
    full = _preview(scheduler_paths, batch_size=100)
    reused_item = next(
        item for item in full.attempts if item.run_id == reused and item.role == "implementer"
    )
    assert reused_item.classification == "unknown"
    assert "codex_unverified_origin" in reused_item.diagnostics
    copy = tmp_path / "schema22-order"
    copy.mkdir()
    shutil.copy2(scheduler_paths["db_path"], copy / "engine.sqlite3")
    _downgrade_to_schema_22(copy / "engine.sqlite3")
    schema22_full = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=copy / "engine.sqlite3",
        artifact_root=scheduler_paths["artifact_root"],
    )
    schema22_reused = next(
        item
        for item in schema22_full.attempts
        if item.run_id == reused and item.role == "implementer"
    )
    assert schema22_reused.classification == "unknown"
    assert "codex_unverified_origin" in schema22_reused.diagnostics
    schema22_limited = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100, max_attempts=1),
        db_path=copy / "engine.sqlite3",
        artifact_root=scheduler_paths["artifact_root"],
    )
    limited_item = next(item for item in schema22_limited.attempts if item.role == "implementer")
    assert limited_item.run_id == reused
    assert limited_item.corrected.total_tokens != 100
    assert limited_item.classification == "unknown"
    assert "codex_unverified_origin" in limited_item.diagnostics
    assert schema22_limited.inventory_complete is False
    assert schema22_limited.fit_to_publish is False


def test_f18_correctable_matches_final_attribution(git_repo, scheduler_paths, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(CUMULATIVE[:2]))
    run_id, _ = _complete_codex(
        git_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=CUMULATIVE[:2],
        review_usage=B,
        review_sequence="findings,no_findings",
        implementer_sequence="success,success",
    )
    _checkpoint(scheduler_paths["db_path"])
    valid = _preview(scheduler_paths, batch_size=100)
    correction = next(
        item
        for item in valid.attempts
        if item.run_id == run_id and item.role == "implementer" and item.stage == "correction"
    )
    assert correction.corrected.total_tokens == 60
    assert correction.correctable is True
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    json_out = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    payload = json.loads(json_out.stdout)
    _assert_text_json_parity(text.stdout, payload)
    json_item = next(
        item for item in payload["attempts"] if item["attempt_id"] == correction.attempt_id
    )
    assert json_item["correctable"] is True
    assert f"id={correction.attempt_id}" in text.stdout
    assert "correctable=true" in text.stdout

    def drop(text_value: str) -> str:
        lines = []
        for line in text_value.splitlines():
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                lines.append(line)
                continue
            usage = event.get("usage") if isinstance(event, dict) else None
            if isinstance(usage, dict) and usage.get("total_tokens") == 160:
                usage["input_tokens"] = 10
                usage["output_tokens"] = 5
                usage["total_tokens"] = 15
            lines.append(json.dumps(event) if isinstance(event, dict) else line)
        return "\n".join(lines) + "\n"

    later = [
        row
        for row in _attempt_rows(scheduler_paths["db_path"], run_id)
        if str(row["component"]) == "codex_implementer"
    ][-1]
    _downgrade_to_schema_22(scheduler_paths["db_path"])
    _rewrite_events(scheduler_paths, later, drop)
    discontinuous = _preview(scheduler_paths, batch_size=100)
    item = next(row for row in discontinuous.attempts if row.attempt_id == later["attempt_id"])
    assert item.corrected.total_tokens is None
    assert item.classification == "unknown"
    assert item.correctable is False
    text = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "text"]
    )
    json_out = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    payload = json.loads(json_out.stdout)
    json_item = next(row for row in payload["attempts"] if row["attempt_id"] == later["attempt_id"])
    assert json_item["correctable"] is False
    assert "correctable=false" in text.stdout
    _assert_text_json_parity(text.stdout, payload)


def _drop_cursor_facts(database: Path) -> None:
    with sqlite3.connect(database) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'cursor'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


def _preview_database(database: Path, artifacts: Path, **overrides: object):
    request = parse_usage_recalculate_request(
        all_runs=True,
        check=True,
        batch_size=int(overrides.get("batch_size", 100)),
        max_attempts=int(overrides.get("max_attempts", 100000)),
    )
    return run_usage_recalculate(request, db_path=database, artifact_root=artifacts)


def test_f04_split_increase_and_independent_conflict_preview(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_r18_r22_r24_sdk_events(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, "split", "increase"
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    facts = _preview_database(db, artifacts)
    facts_item = _cursor_implementer(facts)
    assert facts_item.corrected.total_tokens == 20
    assert facts_item.classification == "conflict"
    bare = tmp_path / "bare-split"
    bare.mkdir()
    shutil.copy2(db, bare / "engine.sqlite3")
    _drop_cursor_facts(bare / "engine.sqlite3")
    bare_receipt = _preview_database(bare / "engine.sqlite3", artifacts)
    bare_item = _cursor_implementer(bare_receipt)
    assert bare_item.corrected.total_tokens == 20
    assert bare_item.classification == "conflict"
    assert "conflicting_cursor_usage_evidence" in bare_item.diagnostics


def test_f04_r27_independent_offset_preview_keeps_twelve(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_r27_independent_offsets(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, False, False, "conflict"
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    facts_item = _cursor_implementer(_preview_database(db, artifacts))
    assert facts_item.corrected.total_tokens == 12
    assert facts_item.classification == "conflict"
    bare = tmp_path / "bare-r27"
    bare.mkdir()
    shutil.copy2(db, bare / "engine.sqlite3")
    _drop_cursor_facts(bare / "engine.sqlite3")
    bare_item = _cursor_implementer(_preview_database(bare / "engine.sqlite3", artifacts))
    assert bare_item.corrected.total_tokens == 12
    assert bare_item.classification == "conflict"


@pytest.mark.parametrize("case", ["sanitized_reasoning", "contradictory"])
def test_f04_r17_sanitized_terminal_preview(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, case
) -> None:
    run_r17_sanitized_terminal(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, False, case
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    expected = None if case == "contradictory" else 20
    facts_item = _cursor_implementer(_preview_database(db, artifacts))
    assert facts_item.corrected.total_tokens == expected
    if case == "sanitized_reasoning":
        assert facts_item.classification == "partial"
        assert "invalid_cursor_usage_evidence" in facts_item.diagnostics
    else:
        assert "conflicting_cursor_usage_evidence" in facts_item.diagnostics
    bare = tmp_path / f"bare-{case}"
    bare.mkdir()
    shutil.copy2(db, bare / "engine.sqlite3")
    _drop_cursor_facts(bare / "engine.sqlite3")
    bare_item = _cursor_implementer(_preview_database(bare / "engine.sqlite3", artifacts))
    assert bare_item.corrected.total_tokens == expected
    if case == "sanitized_reasoning":
        assert bare_item.classification == "partial"
        assert "invalid_cursor_usage_evidence" in bare_item.diagnostics
    else:
        assert bare_item.classification == "conflict"
        assert "conflicting_cursor_usage_evidence" in bare_item.diagnostics


@pytest.mark.parametrize("late", [False, True])
def test_f05_unrelated_cursor_publisher_is_conflict(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    baseline = _preview_database(db, artifacts)
    assert _cursor_implementer(baseline).corrected.total_tokens == 20
    copy = tmp_path / f"publisher-{late}"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    with sqlite3.connect(copy / "engine.sqlite3") as conn:
        reviewer = conn.execute(
            """
            SELECT attempt.attempt_id
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE effect.effect_kind LIKE 'codex.%review%'
            ORDER BY attempt.rowid
            """
        ).fetchone()[0]
        conn.execute(
            """
            UPDATE scheduler_usage_attempt_facts
            SET publisher_attempt_id = ?
            WHERE provider = 'cursor'
            """,
            (reviewer,),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = _preview_database(copy / "engine.sqlite3", artifacts)
    item = _cursor_implementer(receipt)
    assert item.classification == "conflict"
    assert receipt.fit_to_publish is False
    assert receipt.fitness == "conflict"


@pytest.mark.parametrize("late", [False, True])
def test_f13_journal_digest_contradiction_conflicts_without_facts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    cursor = next(
        row
        for row in _attempt_rows(db, next(iter(_run_ids(db))))
        if str(row["effect_kind"]) == "cursor.run_turn"
    )
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    stdout = json.loads((run_root / str(cursor["stdout_artifact_path"])).read_text())
    journal = run_root / str(stdout["journal_path"])
    journal.write_bytes(journal.read_bytes() + b" ")
    facts = _preview_database(db, artifacts)
    facts_item = _cursor_implementer(facts)
    assert facts_item.classification == "conflict"
    assert facts.fit_to_publish is False
    bare = tmp_path / f"journal-{late}"
    bare.mkdir()
    shutil.copy2(db, bare / "engine.sqlite3")
    _drop_cursor_facts(bare / "engine.sqlite3")
    bare_receipt = _preview_database(bare / "engine.sqlite3", artifacts)
    bare_item = _cursor_implementer(bare_receipt)
    assert bare_item.classification == "conflict"
    assert bare_receipt.fit_to_publish is False
    assert "cursor_identity_unverified" not in bare_item.missing_evidence


@pytest.mark.parametrize("late", [False, True])
def test_f19_journal_symlink_oversize_and_read_error(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    cursor = next(
        row
        for row in _attempt_rows(db, next(iter(_run_ids(db))))
        if str(row["effect_kind"]) == "cursor.run_turn"
    )
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    stdout = json.loads((run_root / str(cursor["stdout_artifact_path"])).read_text())
    journal = run_root / str(stdout["journal_path"])
    original = journal.read_bytes()
    foreign = tmp_path / "foreign-artifacts"
    foreign.mkdir()
    target = foreign / "linked-journal.jsonl"
    target.write_bytes(original)
    os.chmod(target, 0o600)
    journal.unlink()
    journal.symlink_to(target)
    reads: list[str] = []
    original_read = Path.read_bytes
    original_text = Path.read_text

    def tracked_bytes(self: Path) -> bytes:
        reads.append(str(self.resolve()))
        return original_read(self)

    def tracked_text(self: Path, *args: object, **kwargs: object) -> str:
        reads.append(str(self.resolve()))
        return original_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", tracked_bytes)
    monkeypatch.setattr(Path, "read_text", tracked_text)
    linked = _preview_database(db, artifacts)
    monkeypatch.setattr(Path, "read_bytes", original_read)
    monkeypatch.setattr(Path, "read_text", original_text)
    assert str(target.resolve()) not in reads
    linked_item = _cursor_implementer(linked)
    assert linked_item.classification == "conflict"
    assert linked.fit_to_publish is False
    journal.unlink()
    journal.write_bytes(original)
    os.chmod(journal, 0o600)
    journal.write_bytes(b"x" * (MAX_CURSOR_EVENTS_ARTIFACT_BYTES + 1))
    oversized = _preview_database(db, artifacts)
    assert oversized.inventory_complete is False
    assert oversized.fit_to_publish is False
    journal.write_bytes(original)
    os.chmod(journal, 0o600)
    original_read = ReadOnlyProtectedArtifactStore.read_verified_bytes

    def boom(self, run_id, relative_path, **kwargs):
        if str(relative_path).endswith("dispatch-journal.jsonl"):
            raise OSError("journal read failed")
        return original_read(self, run_id, relative_path, **kwargs)

    monkeypatch.setattr(ReadOnlyProtectedArtifactStore, "read_verified_bytes", boom)
    technical = _preview_database(db, artifacts)
    monkeypatch.setattr(ReadOnlyProtectedArtifactStore, "read_verified_bytes", original_read)
    assert technical.inventory_complete is False
    assert technical.fit_to_publish is False
    journal.unlink()
    kept = _preview_database(db, artifacts)
    kept_item = _cursor_implementer(kept)
    assert kept_item.corrected.total_tokens == 20
    assert kept_item.classification != "conflict"


def _sqlite_only_preview(database: Path, tmp_path: Path, name: str):
    dest = tmp_path / name
    dest.mkdir()
    shutil.copy2(database, dest / "engine.sqlite3")
    _checkpoint(dest / "engine.sqlite3")
    return run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=100),
        db_path=dest / "engine.sqlite3",
        artifact_root=dest / "missing",
    )


def _bare_preview(database: Path, artifacts: Path, tmp_path: Path, name: str):
    dest = tmp_path / name
    dest.mkdir()
    shutil.copy2(database, dest / "engine.sqlite3")
    _drop_cursor_facts(dest / "engine.sqlite3")
    return _preview_database(dest / "engine.sqlite3", artifacts)


@pytest.mark.parametrize(
    "case,expected,classification,diagnostic",
    [
        ("omitted", 20, "known", None),
        ("zero", 20, "known", None),
        ("independent", 20, "partial", "invalid_cursor_usage_evidence"),
        ("extension", 20, "known", None),
    ],
)
def test_f04_r28_valid_stream_preview(
    git_repo,
    isolated_xdg,
    fake_clis,
    monkeypatch,
    tmp_path,
    case,
    expected,
    classification,
    diagnostic,
) -> None:
    run_r28_valid_stream_controls(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, case)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    for receipt in (
        _preview_database(db, artifacts),
        _sqlite_only_preview(db, tmp_path, f"sqlite-r28-{case}"),
        _bare_preview(db, artifacts, tmp_path, f"bare-r28-{case}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == expected
        assert item.classification == classification
        if diagnostic:
            assert diagnostic in item.diagnostics


@pytest.mark.parametrize("mode", ["replay", "lost"])
def test_f04_agree_replay_preview_counts_twenty(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode
) -> None:
    run_r18_r22_r24_sdk_events(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode, "agree"
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-{mode}-agree"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == 20
        assert item.classification == "known"


@pytest.mark.parametrize("lost", [False, True])
def test_f04_invalid_split_preview_extends_to_twenty(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost
) -> None:
    run_r17_r18_recovered_diagnostics(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, "invalid_split"
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-split-{lost}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == 20
        assert item.classification == "partial"
        assert "invalid_cursor_usage_evidence" in item.diagnostics


def test_f04_first_replay_conflict_preview_keeps_twelve(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_r18_r21_r23_first_replay(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, "conflict"
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, "bare-first-replay"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == 12
        assert item.classification == "conflict"
        assert "conflicting_cursor_usage_evidence" in item.diagnostics


@pytest.mark.parametrize(
    "terminal,expected,classification",
    [(None, 12, "partial"), (8, 12, "conflict"), (20, 20, "known")],
)
def test_f20_active_abort_preview(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, terminal, expected, classification
) -> None:
    run_r13_active_abort(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, terminal)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-abort-{terminal}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == expected
        assert item.classification == classification
        assert "cursor_identity_mismatch" not in item.diagnostics
        if classification == "conflict":
            assert "conflicting_cursor_usage_evidence" in item.diagnostics


@pytest.mark.parametrize("terminal", [None, 20])
@pytest.mark.parametrize("case", ["contradiction", "malformed", "independent"])
def test_f20_abort_checkpoint_preview(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, terminal, case
) -> None:
    run_r13_active_abort_checkpoint(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, terminal, case
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    expected = 12 if case == "independent" else terminal if case == "malformed" else None
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-ckpt-{case}-{terminal}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == expected
        if case == "independent":
            assert item.classification == "conflict"
            assert "conflicting_cursor_usage_evidence" in item.diagnostics
        elif case == "malformed":
            assert "invalid_cursor_usage_evidence" in item.diagnostics
            if expected is None:
                assert item.classification == "unknown"
        else:
            assert item.classification == "conflict"
            assert "conflicting_cursor_usage_evidence" in item.diagnostics
        assert "cursor_identity_mismatch" not in item.diagnostics


@pytest.mark.parametrize(
    "terminal,expected,classification",
    [(False, 12, "partial"), (20, 20, "partial"), ("bad", 12, "conflict")],
)
def test_f20_killed_sdk_stream_preview(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, terminal, expected, classification
) -> None:
    run_f04_killed_sdk_stream(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, terminal)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-killed-{terminal}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == expected
        assert item.classification == classification
        if classification == "conflict":
            assert "conflicting_cursor_usage_evidence" in item.diagnostics


@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("case", ["conflict_abort", "conflict_abort_empty"])
def test_f16_conflict_abort_preview_keeps_established_evidence(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, case
) -> None:
    run_r17_r18_recovered_diagnostics(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, case
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    expected = None if case.endswith("_empty") else 12
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-{case}-{lost}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == expected
        assert item.classification == "conflict"
        assert "conflicting_cursor_usage_evidence" in item.diagnostics


@pytest.mark.parametrize("late", [True, "equal", "equal_optional", "lost_reconciliation"])
def test_f05_substituted_logical_publisher_is_conflict(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    copy = tmp_path / f"logical-{late}"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    with sqlite3.connect(copy / "engine.sqlite3") as conn:
        logical = conn.execute(
            "SELECT logical_attempt_id FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
        ).fetchone()[0]
        conn.execute(
            "UPDATE scheduler_usage_attempt_facts SET publisher_attempt_id=? WHERE provider='cursor'",
            (logical,),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = _preview_database(copy / "engine.sqlite3", artifacts)
    item = _cursor_implementer(receipt)
    assert item.classification == "conflict"
    assert receipt.fit_to_publish is False
    assert receipt.fitness == "conflict"


@pytest.mark.parametrize("mode", ["disjoint", "overlap"])
def test_f05_r12_substituted_logical_publisher_is_conflict(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode
) -> None:
    run_r12_r13_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    copy = tmp_path / f"logical-r12-{mode}"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    with sqlite3.connect(copy / "engine.sqlite3") as conn:
        logical = conn.execute(
            "SELECT logical_attempt_id FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
        ).fetchone()[0]
        conn.execute(
            "UPDATE scheduler_usage_attempt_facts SET publisher_attempt_id=? WHERE provider='cursor'",
            (logical,),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = _preview_database(copy / "engine.sqlite3", artifacts)
    assert _cursor_implementer(receipt).classification == "conflict"
    assert receipt.fit_to_publish is False


def test_f05_r28_substituted_logical_publisher_is_conflict(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_r28_valid_stream_controls(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, "omitted"
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    copy = tmp_path / "logical-r28"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    with sqlite3.connect(copy / "engine.sqlite3") as conn:
        logical = conn.execute(
            "SELECT logical_attempt_id FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
        ).fetchone()[0]
        conn.execute(
            "UPDATE scheduler_usage_attempt_facts SET publisher_attempt_id=? WHERE provider='cursor'",
            (logical,),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    receipt = _preview_database(copy / "engine.sqlite3", artifacts)
    assert _cursor_implementer(receipt).classification == "conflict"
    assert receipt.fit_to_publish is False


def _mutate_selected_publisher_observation(db: Path, artifacts: Path) -> None:
    run_id = next(iter(_run_ids(db)))
    run_root = run_artifact_root(artifacts, run_id)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        publisher = conn.execute(
            """
            SELECT attempt.* FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE effect.effect_kind = 'cursor.reconcile_sdk_run'
            ORDER BY attempt.rowid DESC LIMIT 1
            """
        ).fetchone()
    stdout = json.loads((run_root / str(publisher["stdout_artifact_path"])).read_text())
    bindings = stdout.get("usage_observations") or []
    if bindings:
        path = run_root / str(bindings[0]["path"])
    else:
        record = json.loads((run_root / str(stdout["reconciliation_record_path"])).read_text())
        digest = str(record["usage_observation_sha256"])
        path = run_root / "usage" / "revisions" / digest[:2] / f"{digest}.json"
    path.write_bytes(path.read_bytes() + b" ")


@pytest.mark.parametrize("late", [True, "lost_reconciliation"])
def test_f13_mutated_publisher_observation_conflicts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    _mutate_selected_publisher_observation(db, artifacts)
    facts = _preview_database(db, artifacts)
    bare = _bare_preview(db, artifacts, tmp_path, f"bare-obs-{late}")
    for receipt in (facts, bare):
        assert _cursor_implementer(receipt).classification == "conflict"
        assert receipt.fit_to_publish is False
        assert "usage_source_digest_mismatch" in _cursor_implementer(receipt).diagnostics


def test_f13_r28_mutated_publisher_observation_conflicts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_r28_valid_stream_controls(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, "omitted"
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    _mutate_selected_publisher_observation(db, artifacts)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, "bare-obs-r28"),
    ):
        assert _cursor_implementer(receipt).classification == "conflict"
        assert receipt.fit_to_publish is False


def test_f13_r12_mutated_publisher_observation_conflicts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_r12_r13_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, "disjoint")
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    _mutate_selected_publisher_observation(db, artifacts)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, "bare-obs-r12"),
    ):
        assert _cursor_implementer(receipt).classification == "conflict"
        assert receipt.fit_to_publish is False


def _mutate_cursor_events(database: Path, *, key: bool) -> None:
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            """
            SELECT observation_id, provenance_json, native_payload
            FROM scheduler_usage_observations
            WHERE provider='cursor' ORDER BY rowid DESC LIMIT 1
            """
        ).fetchone()
        provenance = json.loads(row[1])
        native = json.loads(row[2])
        events = provenance.get("cursor_events") or {}
        assert events
        event_key = next(iter(events))
        if key:
            events["mutated-offset"] = events.pop(event_key)
        else:
            contradicted = int(native["total_tokens"]) + 1
            events[event_key]["total_tokens"] = contradicted
            events[event_key]["input_tokens"] = contradicted
        provenance["cursor_events"] = events
        conn.execute(
            "UPDATE scheduler_usage_observations SET provenance_json=? WHERE observation_id=?",
            (json.dumps(provenance), row[0]),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("key", [True, False])
def test_f07_cursor_event_provenance_contradiction_conflicts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late, key
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    baseline = _preview_database(db, artifacts)
    copy = tmp_path / f"events-{late}-{key}"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    _mutate_cursor_events(copy / "engine.sqlite3", key=key)
    mutated = _preview_database(copy / "engine.sqlite3", artifacts)
    assert mutated.input_digest != baseline.input_digest
    assert mutated.proposal_digest != baseline.proposal_digest
    assert mutated.fitness == "conflict"
    assert mutated.fit_to_publish is False
    paged = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True, batch_size=1),
        db_path=copy / "engine.sqlite3",
        artifact_root=artifacts,
    )
    assert paged.input_digest == mutated.input_digest
    assert paged.proposal_digest == mutated.proposal_digest


@pytest.mark.parametrize("mode", ["disjoint", "overlap"])
@pytest.mark.parametrize("key", [True, False])
def test_f07_r12_cursor_event_provenance_contradiction_conflicts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode, key
) -> None:
    run_r12_r13_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, mode)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    baseline = _preview_database(db, artifacts)
    copy = tmp_path / f"events-r12-{mode}-{key}"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    _mutate_cursor_events(copy / "engine.sqlite3", key=key)
    mutated = _preview_database(copy / "engine.sqlite3", artifacts)
    assert mutated.input_digest != baseline.input_digest
    assert mutated.fitness == "conflict"
    assert mutated.fit_to_publish is False


@pytest.mark.parametrize("late", [False, True])
def test_f19_inaccessible_journal_parent_is_incomplete(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    cursor = next(
        row
        for row in _attempt_rows(db, next(iter(_run_ids(db))))
        if str(row["effect_kind"]) == "cursor.run_turn"
    )
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    stdout = json.loads((run_root / str(cursor["stdout_artifact_path"])).read_text())
    journal = run_root / str(stdout["journal_path"])
    parent = journal.parent
    mode = parent.stat().st_mode
    os.chmod(parent, 0o000)
    try:
        receipt = _preview_database(db, artifacts)
    finally:
        os.chmod(parent, mode)
    item = _cursor_implementer(receipt)
    assert receipt.inventory_complete is False
    assert receipt.fit_to_publish is False
    assert receipt.fitness == "blocked"
    assert "usage_source_read_error" in item.diagnostics
    assert "usage_source_absent_kept_verified" not in item.diagnostics


def _cursor_turns(receipt):
    return [
        item
        for item in receipt.attempts
        if item.provider == "cursor" and item.effect_kind == "cursor.run_turn"
    ]


def test_f04_deadline_keeps_validated_twenty(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_r12_r13_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, "deadline")
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, "bare-deadline"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == 20
        assert item.classification == "partial"


@pytest.mark.parametrize(
    "lost,invalid,reverse,stream",
    [
        (True, False, False, False),
        (True, False, False, True),
        (True, False, True, True),
        (True, True, False, True),
        (False, False, True, True),
    ],
)
def test_f04_r17_valid_twenty_survives_rejected_sibling(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, invalid, reverse, stream
) -> None:
    run_r17_equal_terminal_types(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, invalid, reverse, stream
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-r17-{lost}-{invalid}-{reverse}-{stream}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == 20
        assert item.classification == "partial"
        assert "invalid_cursor_usage_evidence" in item.diagnostics


@pytest.mark.parametrize("late", [True, "lost_reconciliation", "equal"])
def test_f05_pending_reconciliation_obligation_keeps_original(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    sends = tmp_path / "sends"
    monkeypatch.setenv("FAKE_CURSOR_SDK_SEND_COUNTER", str(sends))
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_STREAM_USAGE_SEQUENCE_JSON",
        json.dumps([_sdk(20 if late == "equal" else 12)]),
    )
    monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(_sdk(20)))
    monkeypatch.setenv("FAKE_CURSOR_SDK_TRIGGER_DEADLINE", "1")
    if late == "lost_reconciliation":
        monkeypatch.setenv("AI_DEV_LOOP_SDK_INTERRUPT_AFTER", "reconciliation_record")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_SUCCESS", "1")
    monkeypatch.setenv("FAKE_CURSOR_SDK_REPLAY_USAGE_SEQUENCE_JSON", "[]")
    run, db, root, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Usage SDK"
    )
    for _ in range(60):
        if any(
            item.action == "cursor_sdk_reconciliation_requested"
            for item in tick.run_once().run_receipts
        ):
            break
    store.usage_write_fault = "update_fact"
    _tick_until_kind(tick, store, run, "completed", limit=160)
    with store.begin_read() as conn:
        fact = conn.execute(
            "SELECT * FROM scheduler_usage_attempt_facts WHERE provider='cursor'"
        ).fetchone()
        observation = conn.execute(
            """
            SELECT publisher_attempt_id, import_origin,
                   json_extract(normalized_payload,'$.total_tokens')
            FROM scheduler_usage_observations WHERE provider='cursor'
            """
        ).fetchone()
        assert fact["settlement_status"] == "pending"
        assert fact["publisher_attempt_id"] != fact["logical_attempt_id"]
        assert observation[0] == fact["logical_attempt_id"]
        assert observation[1] == "ingestion"
        prefix = 20 if late == "equal" else 12
        assert observation[2] == prefix
        publisher = str(fact["publisher_attempt_id"])
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    backup = tmp_path / f"pending-{late}.sqlite3"
    shutil.copy2(db, backup)
    _checkpoint(backup)
    for receipt in (
        _preview_database(backup, artifacts),
        _sqlite_only_preview(backup, tmp_path, f"sqlite-pending-{late}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.original.total_tokens == prefix
        assert item.classification == "debt"
        assert receipt.summary.pending == 1
        assert receipt.fit_to_publish is False
        assert "usage_statistics_corrupt" not in item.diagnostics
    restarted = _restart_tick(git_repo, db, root)
    restarted.run_once()
    for _ in range(2):
        with restarted.store.begin_immediate() as conn:
            settle_ingested_attempt_usage(
                restarted.store,
                restarted.artifacts,
                conn,
                attempt_id=publisher,
                now=datetime.now(UTC),
            )
    restarted.run_once()
    _checkpoint(db)
    restored = _cursor_implementer(_preview_database(db, artifacts))
    assert restored.corrected.total_tokens == 20
    assert restored.classification == "known"


def _mutate_pinned_diagnostic_metadata(database: Path, artifacts: Path) -> None:
    run_id = next(iter(_run_ids(database)))
    run_root = run_artifact_root(artifacts, run_id)
    with sqlite3.connect(database) as conn:
        conn.row_factory = sqlite3.Row
        publishers = list(
            conn.execute(
                """
                SELECT attempt.*
                FROM scheduler_attempts AS attempt
                JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
                WHERE effect.effect_kind = 'cursor.reconcile_sdk_run'
                ORDER BY attempt.rowid
                """
            )
        )
    mutated = 0
    for publisher in publishers:
        stdout = json.loads((run_root / str(publisher["stdout_artifact_path"])).read_text())
        record_path = stdout.get("reconciliation_record_path")
        if not record_path:
            continue
        record = json.loads((run_root / str(record_path)).read_text())
        if record.get("usage_observation_sha256"):
            continue
        if not (
            record.get("usage_conflict_metadata_sha256")
            or record.get("usage_invalid_metadata_sha256")
        ):
            continue
        path = run_root / cursor_sdk_attempt_metadata_rel(1, str(publisher["attempt_id"]))
        path.write_bytes(path.read_bytes() + b" ")
        mutated += 1
    assert mutated >= 1


@pytest.mark.parametrize("case", ["conflict_abort", "conflict_only", "only_get"])
def test_f13_altered_pinned_diagnostic_metadata_conflicts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, case
) -> None:
    run_r17_r18_recovered_diagnostics(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, True, case
    )
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    _mutate_pinned_diagnostic_metadata(db, artifacts)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-diag-{case}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.classification == "conflict"
        assert receipt.fit_to_publish is False
        assert "usage_source_digest_mismatch" in item.diagnostics
        assert item.corrected.total_tokens != 20


@pytest.mark.parametrize("late", [True, "lost_reconciliation"])
def test_f13_missing_later_revision_keeps_earlier_snapshot(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    run_id = next(iter(_run_ids(db)))
    run_root = run_artifact_root(artifacts, run_id)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        later = conn.execute(
            """
            SELECT attempt.*
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE effect.effect_kind = 'cursor.reconcile_sdk_run'
            ORDER BY attempt.rowid DESC LIMIT 1
            """
        ).fetchone()
    stdout = json.loads((run_root / str(later["stdout_artifact_path"])).read_text())
    record = json.loads((run_root / str(stdout["reconciliation_record_path"])).read_text())
    digest = str(record["usage_observation_sha256"])
    revision = run_root / "usage" / "revisions" / digest[:2] / f"{digest}.json"
    identity = next((run_root / "usage" / "observations").rglob("*.json"))
    assert revision.is_file() and identity.is_file()
    revision.unlink()
    facts = _preview_database(db, artifacts)
    bare = _bare_preview(db, artifacts, tmp_path, f"bare-rev-{late}")
    facts_item = _cursor_implementer(facts)
    bare_item = _cursor_implementer(bare)
    assert facts_item.corrected.total_tokens == 20
    assert facts_item.classification != "conflict"
    assert bare_item.corrected.total_tokens == 12
    assert bare_item.classification != "conflict"
    identity.write_bytes(identity.read_bytes() + b" ")
    mutated = _bare_preview(db, artifacts, tmp_path, f"bare-rev-mut-{late}")
    assert _cursor_implementer(mutated).classification == "conflict"
    assert mutated.fit_to_publish is False


def _assert_cursor_classes(receipt, expected: list[str]) -> None:
    assert [item.classification for item in _cursor_turns(receipt)] == expected


def test_f21_unknown_creation_hold_is_not_applicable(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_unknown_creation(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    _assert_cursor_classes(_preview_database(db, artifacts), ["not_applicable"])
    _assert_cursor_classes(
        _bare_preview(db, artifacts, tmp_path, "bare-unknown-creation"), ["not_applicable"]
    )


def test_f21_resolved_pre_send_keeps_unsent_then_unknown(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_resolved_pre_send(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    _assert_cursor_classes(_preview_database(db, artifacts), ["not_applicable", "unknown"])
    _assert_cursor_classes(
        _bare_preview(db, artifacts, tmp_path, "bare-resolved-presend"),
        ["not_applicable", "unknown"],
    )


@pytest.mark.parametrize("foreign", [False, True])
def test_f21_abort_pre_send_is_not_applicable(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, foreign
) -> None:
    run_abort_pre_send(foreign, git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    _assert_cursor_classes(_preview_database(db, artifacts), ["not_applicable"])
    _assert_cursor_classes(
        _bare_preview(db, artifacts, tmp_path, f"bare-abort-presend-{foreign}"),
        ["not_applicable"],
    )


@pytest.mark.parametrize(
    "extra_env,reason,expected",
    [
        (
            {"FAKE_CURSOR_SDK_MESSAGE_COUNT": "1"},
            "cursor_sdk_creation_readiness_hold",
            "not_applicable",
        ),
        (
            {"FAKE_CURSOR_SDK_FIRST_SEND_MODE": "message-busy"},
            "cursor_sdk_ambiguous_missing",
            "unknown",
        ),
    ],
)
def test_f21_missing_proof_or_ambiguous_send(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, extra_env, reason, expected
) -> None:
    run_missing_proof(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, extra_env, reason)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    _assert_cursor_classes(_preview_database(db, artifacts), [expected])
    _assert_cursor_classes(
        _bare_preview(db, artifacts, tmp_path, f"bare-proof-{expected}"), [expected]
    )


def _replace_cursor_events(database: Path, value: object, *, omit: bool = False) -> None:
    with sqlite3.connect(database) as conn:
        row = conn.execute(
            """
            SELECT observation_id, provenance_json, source_event_offsets
            FROM scheduler_usage_observations
            WHERE provider='cursor' ORDER BY rowid DESC LIMIT 1
            """
        ).fetchone()
        provenance = json.loads(row[1])
        offsets = json.loads(row[2])
        assert offsets
        if omit:
            provenance.pop("cursor_events", None)
        else:
            provenance["cursor_events"] = value
        conn.execute(
            "UPDATE scheduler_usage_observations SET provenance_json=? WHERE observation_id=?",
            (json.dumps(provenance), row[0]),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


@pytest.mark.parametrize("kind", ["empty", "null"])
def test_f07_present_empty_cursor_events_conflict(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, kind
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, False)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    baseline = _preview_database(db, artifacts)
    copy = tmp_path / f"events-empty-{kind}"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    _replace_cursor_events(copy / "engine.sqlite3", {} if kind == "empty" else None)
    mutated = _preview_database(copy / "engine.sqlite3", artifacts)
    sqlite_only = _sqlite_only_preview(copy / "engine.sqlite3", tmp_path, f"sqlite-empty-{kind}")
    assert mutated.input_digest != baseline.input_digest
    assert mutated.fitness == "conflict"
    assert mutated.fit_to_publish is False
    assert sqlite_only.fitness == "conflict"


def test_f07_historical_cursor_events_omission_stays_ready(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, False)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    copy = tmp_path / "events-omit"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    _replace_cursor_events(copy / "engine.sqlite3", None, omit=True)
    receipt = _preview_database(copy / "engine.sqlite3", artifacts)
    item = _cursor_implementer(receipt)
    assert item.corrected.total_tokens == 20
    assert item.classification == "known"
    assert receipt.fitness == "ready"


@pytest.mark.parametrize("kind", ["empty", "null"])
def test_f07_r12_present_empty_cursor_events_conflict(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, kind
) -> None:
    run_r12_r13_publications(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, "disjoint")
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    baseline = _preview_database(db, artifacts)
    copy = tmp_path / f"events-r12-empty-{kind}"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    _replace_cursor_events(copy / "engine.sqlite3", {} if kind == "empty" else None)
    mutated = _preview_database(copy / "engine.sqlite3", artifacts)
    sqlite_only = _sqlite_only_preview(copy / "engine.sqlite3", tmp_path, f"sqlite-r12-{kind}")
    assert mutated.input_digest != baseline.input_digest
    assert mutated.fitness == "conflict"
    assert sqlite_only.fitness == "conflict"


def _tree_snapshot(root: Path) -> dict[str, tuple[int, int, str]]:
    found: dict[str, tuple[int, int, str]] = {}
    if not root.exists():
        return found
    for path in sorted(root.rglob("*")):
        relative = str(path.relative_to(root))
        if path.is_file():
            found[relative] = (
                path.stat().st_mode,
                path.stat().st_size,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        else:
            found[relative] = (path.stat().st_mode, 0, "dir")
    return found


def _selected_cursor_observation(database: Path) -> str:
    with sqlite3.connect(database) as conn:
        payload = conn.execute(
            "SELECT fact_payload FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'"
        ).fetchone()[0]
    return str(json.loads(payload)["observation_ids"][-1])


def _cursor_observation_files(artifacts: Path, run_id: str) -> list[Path]:
    run_root = run_artifact_root(artifacts, run_id)
    usage = run_root / "usage"
    if not usage.exists():
        return []
    return sorted(path for path in usage.rglob("*.json") if path.is_file())


@pytest.mark.parametrize("lost,case", [(True, "absent_event"), (True, "invalid_event")])
def test_f13_mutated_first_identity_observation_conflicts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, case
) -> None:
    run_r17_first_total(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, lost, case)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    run_id = next(iter(_run_ids(db)))
    observation = next(
        path
        for path in _cursor_observation_files(artifacts, run_id)
        if "observations" in path.parts
    )
    observation.write_bytes(observation.read_bytes() + b" ")
    os.chmod(observation, 0o600)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-f13-{case}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.classification == "conflict"
        assert receipt.fit_to_publish is False
        assert receipt.fitness == "conflict"


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("field", ["dispatch", "path", "digest"])
def test_f05_selected_observation_source_contradiction_conflicts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late, field
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    baseline = _preview_database(db, artifacts)
    copy = tmp_path / f"obs-{late}-{field}"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    selected = _selected_cursor_observation(copy / "engine.sqlite3")
    with sqlite3.connect(copy / "engine.sqlite3") as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT source_dispatch_id FROM scheduler_usage_observations WHERE observation_id = ?",
            (selected,),
        ).fetchone()
        other = conn.execute(
            """
            SELECT dispatch_id FROM scheduler_attempts
            WHERE dispatch_id != ? ORDER BY rowid LIMIT 1
            """,
            (row["source_dispatch_id"],),
        ).fetchone()[0]
        if field == "dispatch":
            conn.execute(
                "UPDATE scheduler_usage_observations SET source_dispatch_id = ? WHERE observation_id = ?",
                (other, selected),
            )
        elif field == "path":
            conn.execute(
                """
                UPDATE scheduler_usage_observations
                SET source_relative_path = ? WHERE observation_id = ?
                """,
                ("cursor/missing-source.json", selected),
            )
        else:
            conn.execute(
                "UPDATE scheduler_usage_observations SET source_digest = ? WHERE observation_id = ?",
                ("0" * 64, selected),
            )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    facts = _preview_database(copy / "engine.sqlite3", artifacts)
    sqlite_only = _sqlite_only_preview(copy / "engine.sqlite3", tmp_path, f"sqlite-{late}-{field}")
    for receipt in (facts, sqlite_only):
        item = _cursor_implementer(receipt)
        assert item.classification == "conflict"
        assert receipt.fit_to_publish is False
        assert receipt.fitness == "conflict"
        assert receipt.input_digest != baseline.input_digest


@pytest.mark.parametrize("name", ["one#1", "two?1", "three%20one"])
def test_f22_immutable_uri_escapes_literal_state_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    receipts = {}
    for label in ("plain", name):
        root = tmp_path / f"{label}-root"
        xdg = root / label
        database = xdg / "ai_dev_loop" / "engine.sqlite3"
        database.parent.mkdir(parents=True)
        SqliteSchedulerStore(database)
        _checkpoint(database)
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(database) + suffix)
            if sidecar.exists() and (suffix == "-shm" or sidecar.stat().st_size == 0):
                sidecar.unlink()
        monkeypatch.setenv("XDG_STATE_HOME", str(xdg))
        monkeypatch.setenv("HOME", str(root / "home"))
        before = _tree_snapshot(root)
        result = runner.invoke(
            app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
        )
        assert result.exit_code == 0, result.stderr
        assert _tree_snapshot(root) == before
        receipts[label] = json.loads(result.stdout)
        assert {path.name for path in root.iterdir()} <= {label, "home"}
        assert not any(path.name in {"one", "two", "three"} for path in root.iterdir())
    assert receipts["plain"]["input_digest"] == receipts[name]["input_digest"]
    assert receipts["plain"]["proposal_digest"] == receipts[name]["proposal_digest"]
    assert receipts["plain"]["inventory_complete"] is True
    wal = Path(str(tmp_path / f"{name}-root" / name / "ai_dev_loop" / "engine.sqlite3") + "-wal")
    wal.write_bytes(b"pending-wal-bytes")
    blocked = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    assert blocked.exit_code != 0
    wal.unlink()


def test_f22_missing_directory_and_readonly_preview_stay_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    missing = tmp_path / "missing#root"
    monkeypatch.setenv("XDG_STATE_HOME", str(missing))
    result = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    assert result.exit_code != 0
    assert not missing.exists()
    xdg = tmp_path / "readonly?root"
    database = xdg / "ai_dev_loop" / "engine.sqlite3"
    database.parent.mkdir(parents=True)
    SqliteSchedulerStore(database)
    _checkpoint(database)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(database) + suffix)
        if sidecar.exists() and (suffix == "-shm" or sidecar.stat().st_size == 0):
            sidecar.unlink()
    os.chmod(database, 0o400)
    os.chmod(database.parent, 0o500)
    monkeypatch.setenv("XDG_STATE_HOME", str(xdg))
    before = _tree_snapshot(xdg)
    opened = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    assert opened.exit_code == 0, opened.stderr
    assert _tree_snapshot(xdg) == before
    os.chmod(database.parent, 0o700)
    os.chmod(database, 0o600)


@pytest.mark.parametrize(
    "builder,late",
    [
        ("r17", True),
        ("lost", "lost_reconciliation"),
    ],
)
def test_f23_unsafe_or_oversized_observation_blocks_publication(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, builder, late
) -> None:
    if builder == "r17":
        run_r17_first_total(
            git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, True, "absent_event"
        )
    else:
        run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    run_id = next(iter(_run_ids(db)))
    files = _cursor_observation_files(artifacts, run_id)
    if builder == "r17":
        target = next(path for path in files if "observations" in path.parts)
    else:
        target = next(path for path in files if "revisions" in path.parts)
    original = target.read_bytes()
    os.chmod(target, 0o644)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-mode-{builder}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.classification == "conflict"
        assert receipt.fit_to_publish is False
    target.write_bytes(original)
    os.chmod(target, 0o600)
    first = next(path for path in files if "observations" in path.parts)
    first.write_bytes(first.read_bytes() + (b" " * (32 * 1024)))
    os.chmod(first, 0o600)
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-over-{builder}"),
    ):
        assert receipt.inventory_complete is False
        assert receipt.fit_to_publish is False
        assert receipt.fitness == "blocked"


def _publish_ledger_into_wal(empty_db: Path, populated_db: Path) -> sqlite3.Connection:
    empty_bytes = empty_db.read_bytes()
    empty_db.write_bytes(empty_bytes)
    writer = sqlite3.connect(empty_db)
    writer.execute("PRAGMA wal_autocheckpoint=0")
    writer.execute("PRAGMA journal_mode=WAL")
    source = sqlite3.connect(populated_db)
    source.backup(writer)
    source.close()
    writer.commit()
    return writer


def test_f08_symlinked_database_wal_guard_matches_physical_file(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, False)
    populated = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    _checkpoint(populated)
    target_root = tmp_path / "target-ledger"
    target_root.mkdir()
    target_db = target_root / "engine.sqlite3"
    SqliteSchedulerStore(target_db)
    _checkpoint(target_db)
    writer = _publish_ledger_into_wal(target_db, populated)
    alias_xdg = tmp_path / "alias-xdg"
    alias_root = alias_xdg / "ai_dev_loop"
    alias_root.mkdir(parents=True)
    alias = alias_root / "engine.sqlite3"
    alias.symlink_to(target_db)
    before_alias = _tree_snapshot(alias_xdg)
    before_target = _tree_snapshot(target_root)
    try:
        run_usage_recalculate(
            parse_usage_recalculate_request(all_runs=True, check=True),
            db_path=target_db,
            artifact_root=target_root / "artifacts",
        )
        raise AssertionError("direct preview opened a nonempty WAL")
    except SchedulerEngineError as exc:
        assert "uncheckpointed WAL" in str(exc)
    try:
        run_usage_recalculate(
            parse_usage_recalculate_request(all_runs=True, check=True),
            db_path=alias,
            artifact_root=alias_root / "artifacts",
        )
        raise AssertionError("symlink preview ignored the physical WAL")
    except SchedulerEngineError as exc:
        assert "uncheckpointed WAL" in str(exc)
    monkeypatch.setenv("XDG_STATE_HOME", str(alias_xdg))
    cli = runner.invoke(
        app, ["scheduler", "usage-recalculate", "--all", "--check", "--output", "json"]
    )
    after_alias = _tree_snapshot(alias_xdg)
    after_target = _tree_snapshot(target_root)
    writer.close()
    assert cli.exit_code != 0
    assert "uncheckpointed WAL" in (cli.stderr + cli.stdout)
    assert after_alias == before_alias
    assert after_target == before_target


def _mark_schema_23_legacy(database: Path) -> None:
    with sqlite3.connect(database) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO scheduler_codex_usage_legacy(attempt_id)
            SELECT attempt_id FROM scheduler_attempts
            """
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")


@pytest.mark.parametrize("schema", ["schema22", "legacy23"])
@pytest.mark.parametrize("field", ["dispatch", "path", "digest"])
def test_f05_codex_selected_observation_source_contradiction_conflicts(
    git_repo, scheduler_paths, monkeypatch, tmp_path, schema, field
) -> None:
    run_s02_codex_counters(git_repo, scheduler_paths, monkeypatch)
    db = scheduler_paths["db_path"]
    artifacts = scheduler_paths["artifact_root"]
    _checkpoint(db)
    copy = tmp_path / f"codex-{schema}-{field}"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    if schema == "schema22":
        _downgrade_to_schema_22(copy / "engine.sqlite3")
    else:
        _mark_schema_23_legacy(copy / "engine.sqlite3")
    baseline = _preview_database(copy / "engine.sqlite3", artifacts)
    with sqlite3.connect(copy / "engine.sqlite3") as conn:
        conn.row_factory = sqlite3.Row
        implementer = conn.execute(
            """
            SELECT fact.fact_payload
            FROM scheduler_usage_attempt_facts AS fact
            WHERE fact.provider = 'codex' AND fact.role = 'implementer'
            """
        ).fetchone()
        reviewer = conn.execute(
            """
            SELECT attempt.dispatch_id
            FROM scheduler_usage_attempt_facts AS fact
            JOIN scheduler_attempts AS attempt
              ON attempt.attempt_id = fact.logical_attempt_id
            WHERE fact.provider = 'codex' AND fact.role = 'reviewer'
            """
        ).fetchone()
        selected = json.loads(implementer["fact_payload"])["observation_ids"][-1]
        if field == "dispatch":
            conn.execute(
                """
                UPDATE scheduler_usage_observations
                SET source_dispatch_id = ? WHERE observation_id = ?
                """,
                (reviewer["dispatch_id"], selected),
            )
        elif field == "path":
            conn.execute(
                """
                UPDATE scheduler_usage_observations
                SET source_relative_path = ? WHERE observation_id = ?
                """,
                ("codex/missing-source.jsonl", selected),
            )
        else:
            conn.execute(
                """
                UPDATE scheduler_usage_observations
                SET source_digest = ? WHERE observation_id = ?
                """,
                ("0" * 64, selected),
            )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    facts = _preview_database(copy / "engine.sqlite3", artifacts)
    sqlite_only = _sqlite_only_preview(
        copy / "engine.sqlite3", tmp_path, f"sqlite-{schema}-{field}"
    )
    assert _known_total(baseline, role="implementer") == 110
    for receipt in (facts, sqlite_only):
        implementer_row = next(item for item in receipt.attempts if item.role == "implementer")
        assert implementer_row.classification == "conflict"
        assert receipt.fit_to_publish is False
        assert receipt.fitness == "conflict"
        assert receipt.input_digest != baseline.input_digest


@pytest.mark.parametrize("fixture", ["r12", "r26"])
def test_f05_reversed_fact_source_digests_conflict(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, fixture
) -> None:
    if fixture == "r12":
        run_r12_r13_publications(
            git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, "disjoint"
        )
    else:
        run_r26_rebuild_revisions(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, False)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    baseline = _preview_database(db, artifacts)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        fact = conn.execute(
            """
            SELECT logical_attempt_id, source_digests
            FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'
            """
        ).fetchone()
        digests = json.loads(fact["source_digests"])
        assert len(digests) >= 2
        conn.execute(
            """
            UPDATE scheduler_usage_attempt_facts
            SET source_digests = ? WHERE logical_attempt_id = ?
            """,
            (json.dumps(list(reversed(digests))), fact["logical_attempt_id"]),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    mutated = _preview_database(db, artifacts)
    sqlite_only = _sqlite_only_preview(db, tmp_path, f"sqlite-order-{fixture}")
    for receipt in (mutated, sqlite_only):
        assert receipt.fitness == "conflict"
        assert receipt.fit_to_publish is False
        assert receipt.input_digest != baseline.input_digest
        assert receipt.proposal_digest != baseline.proposal_digest


@pytest.mark.parametrize("late", [True, "lost_reconciliation"])
def test_f13_missing_logical_result_keeps_later_revision(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            SELECT attempt.*
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE effect.effect_kind = 'cursor.run_turn'
            """
        ).fetchone()
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    (run_root / str(cursor["result_artifact_path"])).unlink()
    for receipt in (
        _preview_database(db, artifacts),
        _bare_preview(db, artifacts, tmp_path, f"bare-result-{late}"),
    ):
        item = _cursor_implementer(receipt)
        assert item.corrected.total_tokens == 20
        assert item.classification != "conflict"
        assert receipt.fitness != "conflict"


def test_f23_missing_metadata_recovery_authenticates_observation(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, False)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    copy = tmp_path / "missing-metadata"
    copy.mkdir()
    shutil.copy2(db, copy / "engine.sqlite3")
    _drop_cursor_facts(copy / "engine.sqlite3")
    with sqlite3.connect(copy / "engine.sqlite3") as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            SELECT attempt.*
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE effect.effect_kind = 'cursor.run_turn'
            """
        ).fetchone()
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    stdout = json.loads((run_root / str(cursor["stdout_artifact_path"])).read_text())
    (run_root / str(stdout["metadata_path"])).unlink()
    observation = next((run_root / "usage" / "observations").rglob("*.json"))
    original = observation.read_bytes()
    observation.write_bytes(original + b" ")
    os.chmod(observation, 0o600)
    mutated = _preview_database(copy / "engine.sqlite3", artifacts)
    assert _cursor_implementer(mutated).classification == "conflict"
    assert mutated.fit_to_publish is False
    observation.write_bytes(original)
    os.chmod(observation, 0o644)
    mode = _preview_database(copy / "engine.sqlite3", artifacts)
    assert _cursor_implementer(mode).classification == "conflict"
    assert mode.fit_to_publish is False
    os.chmod(observation, 0o600)
    observation.write_bytes(original + (b" " * (32 * 1024)))
    os.chmod(observation, 0o600)
    over = _preview_database(copy / "engine.sqlite3", artifacts)
    assert over.inventory_complete is False
    assert over.fit_to_publish is False
    observation.write_bytes(original)
    os.chmod(observation, 0o600)
    observation.unlink()
    absent = _preview_database(copy / "engine.sqlite3", artifacts)
    assert absent.fitness != "conflict"


def _selected_publisher_observation(database: Path, artifacts: Path) -> Path:
    with sqlite3.connect(database) as conn:
        conn.row_factory = sqlite3.Row
        fact = conn.execute(
            """
            SELECT logical_attempt_id, fact_payload
            FROM scheduler_usage_attempt_facts WHERE provider = 'cursor'
            """
        ).fetchone()
        selected = json.loads(fact["fact_payload"])["observation_ids"][-1]
        run_id = conn.execute(
            "SELECT run_id FROM scheduler_attempts WHERE attempt_id = ?",
            (fact["logical_attempt_id"],),
        ).fetchone()[0]
    run_root = run_artifact_root(artifacts, str(run_id))
    revisions = run_root / "usage" / "revisions"
    if revisions.exists():
        found = sorted(path for path in revisions.rglob("*.json") if path.is_file())
        if found:
            return found[0]
    return run_root / "usage" / "observations" / selected[:2] / f"{selected}.json"


@pytest.mark.parametrize("late", [False, True, "lost_reconciliation"])
def test_f23_missing_journal_authenticates_observation(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            SELECT attempt.*
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE effect.effect_kind = 'cursor.run_turn'
            """
        ).fetchone()
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    journal = run_root / cursor_sdk_attempt_journal_rel(str(cursor["attempt_id"]))
    observation = _selected_publisher_observation(db, artifacts)
    original = observation.read_bytes()
    journal.unlink()
    facts_base = _preview_database(db, artifacts)
    bare_base = _bare_preview(db, artifacts, tmp_path, f"bare-journal-{late}")
    facts_item = _cursor_implementer(facts_base)
    bare_item = _cursor_implementer(bare_base)
    assert facts_item.corrected.total_tokens == 20
    assert facts_item.classification != "conflict"
    assert facts_base.fitness != "conflict"
    assert bare_item.classification != "conflict"
    assert bare_item.corrected.total_tokens is None

    observation.write_bytes(original + b" ")
    os.chmod(observation, 0o600)
    for receipt, baseline in (
        (_preview_database(db, artifacts), facts_base),
        (_bare_preview(db, artifacts, tmp_path, f"bare-space-{late}"), bare_base),
    ):
        item = _cursor_implementer(receipt)
        assert item.classification == "conflict"
        assert receipt.fit_to_publish is False
        assert receipt.fitness == "conflict"
        assert receipt.proposal_digest != baseline.proposal_digest
    observation.write_bytes(original)
    os.chmod(observation, 0o600)

    os.chmod(observation, 0o644)
    for receipt, baseline in (
        (_preview_database(db, artifacts), facts_base),
        (_bare_preview(db, artifacts, tmp_path, f"bare-mode-{late}"), bare_base),
    ):
        item = _cursor_implementer(receipt)
        assert item.classification == "conflict"
        assert receipt.fit_to_publish is False
        assert receipt.fitness == "conflict"
        assert receipt.proposal_digest != baseline.proposal_digest
    os.chmod(observation, 0o600)

    observation.write_bytes(original + (b" " * MAX_USAGE_OBSERVATION_BYTES))
    os.chmod(observation, 0o600)
    for receipt, baseline in (
        (_preview_database(db, artifacts), facts_base),
        (_bare_preview(db, artifacts, tmp_path, f"bare-over-{late}"), bare_base),
    ):
        assert receipt.inventory_complete is False
        assert receipt.fit_to_publish is False
        assert receipt.fitness == "blocked"
        assert receipt.proposal_digest != baseline.proposal_digest
    observation.write_bytes(original)
    os.chmod(observation, 0o600)


def _assert_dependency_conflict(receipt, baseline) -> None:
    assert receipt.fit_to_publish is False
    assert receipt.fitness == "conflict"
    assert receipt.input_digest != baseline.input_digest
    assert receipt.proposal_digest != baseline.proposal_digest


def _assert_dependency_blocked(receipt, baseline) -> None:
    assert receipt.inventory_complete is False
    assert receipt.fit_to_publish is False
    assert receipt.fitness == "blocked"
    assert receipt.input_digest != baseline.input_digest
    assert receipt.proposal_digest != baseline.proposal_digest


def test_f13_direct_missing_sibling_still_verifies_journal(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, False)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            SELECT attempt.*
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE effect.effect_kind = 'cursor.run_turn'
            """
        ).fetchone()
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    stdout = json.loads((run_root / str(cursor["stdout_artifact_path"])).read_text())
    metadata = run_root / str(stdout["metadata_path"])
    journal = run_root / cursor_sdk_attempt_journal_rel(str(cursor["attempt_id"]))
    observation = _selected_publisher_observation(db, artifacts)
    original_meta = metadata.read_bytes()
    original_journal = journal.read_bytes()
    original_obs = observation.read_bytes()

    def exercise(absent: Path, original_absent: bytes, prefix: str) -> None:
        absent.unlink()
        facts_base = _preview_database(db, artifacts)
        bare_base = _bare_preview(db, artifacts, tmp_path, f"bare-{prefix}")
        facts_item = _cursor_implementer(facts_base)
        assert facts_item.corrected.total_tokens == 20
        assert facts_item.classification != "conflict"
        assert facts_base.fitness != "conflict"
        assert _cursor_implementer(bare_base).classification != "conflict"
        journal.write_bytes(original_journal + b" ")
        os.chmod(journal, 0o600)
        for receipt, baseline in (
            (_preview_database(db, artifacts), facts_base),
            (_bare_preview(db, artifacts, tmp_path, f"bare-{prefix}-space"), bare_base),
        ):
            assert _cursor_implementer(receipt).classification == "conflict"
            _assert_dependency_conflict(receipt, baseline)
        journal.write_bytes(original_journal)
        os.chmod(journal, 0o600)
        journal.write_bytes(original_journal + (b"x" * (MAX_CURSOR_EVENTS_ARTIFACT_BYTES + 1)))
        os.chmod(journal, 0o600)
        for receipt, baseline in (
            (_preview_database(db, artifacts), facts_base),
            (_bare_preview(db, artifacts, tmp_path, f"bare-{prefix}-over"), bare_base),
        ):
            _assert_dependency_blocked(receipt, baseline)
        journal.write_bytes(original_journal)
        os.chmod(journal, 0o600)
        absent.write_bytes(original_absent)
        os.chmod(absent, 0o600)

    exercise(metadata, original_meta, "missing-meta")
    exercise(observation, original_obs, "missing-obs")


@pytest.mark.parametrize("late", [True, "lost_reconciliation"])
def test_f13_late_missing_journal_still_verifies_metadata(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late
) -> None:
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, late)
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    artifacts = isolated_xdg / "state" / "ai_dev_loop" / "artifacts"
    _checkpoint(db)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        cursor = conn.execute(
            """
            SELECT attempt.*
            FROM scheduler_attempts AS attempt
            JOIN scheduler_effects AS effect ON effect.dispatch_id = attempt.dispatch_id
            WHERE effect.effect_kind = 'cursor.run_turn'
            """
        ).fetchone()
    run_root = run_artifact_root(artifacts, str(cursor["run_id"]))
    observation = _selected_publisher_observation(db, artifacts)
    payload = json.loads(observation.read_text())
    metadata = run_root / str(payload["source_artifact_path"])
    assert hashlib.sha256(metadata.read_bytes()).hexdigest() == payload["source_artifact_sha256"]
    journal = run_root / cursor_sdk_attempt_journal_rel(str(cursor["attempt_id"]))
    original_meta = metadata.read_bytes()
    original_journal = journal.read_bytes()

    metadata.write_bytes(original_meta + b" ")
    os.chmod(metadata, 0o600)
    present = _bare_preview(db, artifacts, tmp_path, f"present-meta-{late}")
    assert _cursor_implementer(present).classification == "conflict"
    assert present.fit_to_publish is False
    metadata.write_bytes(original_meta)
    os.chmod(metadata, 0o600)

    journal.unlink()
    facts_base = _preview_database(db, artifacts)
    bare_base = _bare_preview(db, artifacts, tmp_path, f"bare-late-{late}")
    facts_item = _cursor_implementer(facts_base)
    bare_item = _cursor_implementer(bare_base)
    assert facts_item.corrected.total_tokens == 20
    assert facts_item.classification != "conflict"
    assert facts_base.fitness != "conflict"
    assert bare_item.classification != "conflict"
    assert bare_item.corrected.total_tokens is None

    metadata.write_bytes(original_meta + b" ")
    os.chmod(metadata, 0o600)
    for receipt, baseline in (
        (_preview_database(db, artifacts), facts_base),
        (_bare_preview(db, artifacts, tmp_path, f"bare-late-space-{late}"), bare_base),
    ):
        assert _cursor_implementer(receipt).classification == "conflict"
        _assert_dependency_conflict(receipt, baseline)
    metadata.write_bytes(original_meta)
    os.chmod(metadata, 0o600)

    metadata.write_bytes(original_meta + (b"x" * (MAX_CURSOR_EVENTS_ARTIFACT_BYTES + 1)))
    os.chmod(metadata, 0o600)
    for receipt, baseline in (
        (_preview_database(db, artifacts), facts_base),
        (_bare_preview(db, artifacts, tmp_path, f"bare-late-over-{late}"), bare_base),
    ):
        _assert_dependency_blocked(receipt, baseline)
    metadata.write_bytes(original_meta)
    os.chmod(metadata, 0o600)
    journal.write_bytes(original_journal)
    os.chmod(journal, 0o600)


@pytest.fixture(params=[False, True, "lost_reconciliation"])
def sdk_replay_sources(request, git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path):
    run_f03_f04_sdk_replay(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path, request.param)
    state = isolated_xdg / "state" / "ai_dev_loop"
    db, artifacts = state / "engine.sqlite3", state / "artifacts"
    _checkpoint(db)
    run_id = next(iter(_run_ids(db)))
    cursor = next(
        row for row in _attempt_rows(db, run_id) if row["effect_kind"] == "cursor.run_turn"
    )
    root = run_artifact_root(artifacts, run_id)
    observation = json.loads(_selected_publisher_observation(db, artifacts).read_text())
    return (
        db,
        artifacts,
        {
            "journal": root / cursor_sdk_attempt_journal_rel(cursor["attempt_id"]),
            "metadata": root / observation["source_artifact_path"],
        },
    )


@pytest.mark.parametrize("source", ["journal", "metadata"])
def test_f19_linked_parent_blocks_reads(sdk_replay_sources, source, tmp_path, monkeypatch):
    db, artifacts, files = sdk_replay_sources
    path = files[source]
    foreign = path.parent.rename(tmp_path / "foreign")
    path.parent.symlink_to(foreign, target_is_directory=True)
    target = foreign / path.name
    reads = []
    original_open = Path.open

    def guarded_open(self, *args, **kwargs):
        if self.resolve() == target:
            reads.append(self)
            raise OSError("unexpected read of an unsafe source")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    receipt = _preview_database(db, artifacts)
    assert not reads
    assert _cursor_implementer(receipt).classification == "conflict"
    assert receipt.fit_to_publish is False
    path.parent.unlink()
    path.parent.symlink_to(path.parent.with_name("missing"), target_is_directory=True)
    dangling = _preview_database(db, artifacts)
    assert _cursor_implementer(dangling).classification == "conflict"
    assert not dangling.fit_to_publish
    path.parent.unlink()
    foreign.rename(path.parent)
    target = path
    path.chmod(0o644)
    unsafe = _preview_database(db, artifacts)
    assert not reads
    assert _cursor_implementer(unsafe).classification == "conflict"
    assert unsafe.fit_to_publish is False

    # A valid source reaches the guard. Its injected I/O failure must block inventory.
    path.chmod(0o600)
    technical = _preview_database(db, artifacts)
    assert reads
    assert not technical.inventory_complete
    assert not technical.fit_to_publish
    assert "usage_source_read_error" in _cursor_implementer(technical).diagnostics


def test_f07_additional_source_loss_changes_both_digests(sdk_replay_sources):
    db, artifacts, files = sdk_replay_sources
    files["journal"].unlink()
    first = _preview_database(db, artifacts)
    files["metadata"].unlink()
    second = _preview_database(db, artifacts)
    for receipt in (first, second):
        assert receipt.fitness == "ready"
        assert _cursor_implementer(receipt).corrected.total_tokens == 20
    assert first.input_digest != second.input_digest
    assert first.proposal_digest != second.proposal_digest


@pytest.mark.parametrize("source", ["journal", "metadata"])
def test_f07_distinct_conflicting_bytes(sdk_replay_sources, source, tmp_path):
    db, artifacts, files = sdk_replay_sources
    path = files[source]
    original = path.read_bytes()
    path.write_bytes(original + b" ")
    first = _preview_database(db, artifacts)
    path.write_bytes(original + b"  ")
    second = _preview_database(db, artifacts)
    for receipt in (first, second):
        assert _cursor_implementer(receipt).classification == "conflict"
        assert receipt.fit_to_publish is False
        assert str(tmp_path) not in receipt.model_dump_json()
    assert first.summary == second.summary
    _assert_dependency_conflict(second, first)
    copy = tmp_path / "copy"
    shutil.copytree(artifacts, copy)
    paged = _preview_database(db, copy, batch_size=1)
    assert paged.input_digest == second.input_digest
    assert paged.proposal_digest == second.proposal_digest

    sibling = files["metadata" if source == "journal" else "journal"]
    sibling.unlink()
    remaining = _preview_database(db, artifacts)
    path.write_bytes(original + b" ")
    changed = _preview_database(db, artifacts)
    assert remaining.fitness == "conflict"
    assert remaining.summary == changed.summary
    _assert_dependency_conflict(changed, remaining)


@pytest.mark.parametrize("level", ["artifacts", "runs", "run"])
def test_f19_protected_directory_symlink(sdk_replay_sources, level, monkeypatch, tmp_path):
    db, artifacts, _ = sdk_replay_sources
    root = run_artifact_root(artifacts, next(iter(_run_ids(db))))
    directory = {"artifacts": artifacts, "runs": root.parent, "run": root}[level]
    saved = directory.rename(tmp_path / "saved")
    absent = _preview_database(db, artifacts)
    assert absent.fit_to_publish
    assert _cursor_implementer(absent).corrected.total_tokens == 20

    reads = []
    original_open = Path.open

    def guarded_open(self, *args, **kwargs):
        if self.is_relative_to(directory) or self.is_relative_to(target):
            reads.append(self)
            raise OSError("unexpected read through protected directory link")
        return original_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    for target in (tmp_path / "missing", saved):
        directory.symlink_to(target, target_is_directory=True)
        receipt = _preview_database(db, artifacts)
        assert not reads
        assert directory.is_symlink()
        assert _cursor_implementer(receipt).classification == "conflict"
        _assert_dependency_conflict(receipt, absent)
        directory.unlink()
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("facts", [True, False])
@pytest.mark.parametrize("fixed", ["metadata", "journal"])
def test_f07_fixed_sibling_conflict(sdk_replay_sources, facts, fixed, tmp_path):
    db, artifacts, files = sdk_replay_sources
    if not facts:
        _drop_cursor_facts(db)
    sibling = files["journal" if fixed == "metadata" else "metadata"]
    original = sibling.read_bytes()
    files[fixed].write_bytes(files[fixed].read_bytes() + b" ")
    receipts = []
    for suffix in (b"", b" ", b"  ", None):
        if suffix is None:
            sibling.unlink()
        else:
            sibling.write_bytes(original + suffix)
        receipt = _preview_database(db, artifacts)
        item = _cursor_implementer(receipt)
        assert item.classification == "conflict"
        assert receipt.fitness == "conflict"
        assert not receipt.fit_to_publish
        assert str(tmp_path) not in receipt.model_dump_json()
        assert sibling.name not in receipt.model_dump_json()
        receipts.append(receipt)

    late = any(item.effect_kind == "cursor.reconcile_sdk_run" for item in receipts[0].attempts)
    if not facts and late and fixed == "metadata":
        # Only the intact journal still authenticates the direct event prefix.
        assert [_cursor_implementer(r).corrected.total_tokens for r in receipts] == [
            12,
            None,
            None,
            None,
        ]
        assert all(r.summary == receipts[1].summary for r in receipts[2:])
    else:
        assert all(r.summary == receipts[0].summary for r in receipts)
    assert len({r.input_digest for r in receipts}) == 4
    assert len({r.proposal_digest for r in receipts}) == 4
    copy = tmp_path / "copy"
    shutil.copytree(artifacts, copy)
    paged = _preview_database(db, copy, batch_size=1)
    assert paged.input_digest == receipts[-1].input_digest
    assert paged.proposal_digest == receipts[-1].proposal_digest

    if late and facts and fixed == "metadata":
        # The first turn binds its own metadata separately from the publisher.
        run_id = next(iter(_run_ids(db)))
        root = run_artifact_root(artifacts, run_id)
        cursor = next(
            row for row in _attempt_rows(db, run_id) if row["effect_kind"] == "cursor.run_turn"
        )
        outcome = json.loads((root / cursor["stdout_artifact_path"]).read_text())
        direct = root / outcome["metadata_path"]
        assert direct != files["metadata"]
        direct.write_bytes(direct.read_bytes() + b" ")
        changed = _preview_database(db, artifacts)
        assert changed.summary == receipts[-1].summary
        _assert_dependency_conflict(changed, receipts[-1])


def _sdk_bound_files(db, artifacts, files):
    run_id = next(iter(_run_ids(db)))
    root = run_artifact_root(artifacts, run_id)
    outcomes = {}
    for row in _attempt_rows(db, run_id):
        kind = row["effect_kind"]
        if kind in {"cursor.run_turn", "cursor.reconcile_sdk_run"}:
            outcomes[kind] = authenticate_process_attempt(root, row, effect_kind=kind).outcome

    def verified(path, digest):
        assert hashlib.sha256(path.read_bytes()).hexdigest() == digest
        return path

    direct = outcomes["cursor.run_turn"]
    assert verified(root / direct["journal_path"], direct["journal_sha256"]) == files["journal"]
    (binding,) = direct["usage_observations"]
    paths = {
        "journal": files["journal"],
        "direct_metadata": verified(root / direct["metadata_path"], direct["metadata_sha256"]),
        "direct_observation": verified(root / binding["path"], binding["sha256"]),
    }
    publisher = outcomes.get("cursor.reconcile_sdk_run", direct)
    selected = _selected_publisher_observation(db, artifacts)
    if "metadata_path" in publisher:
        (binding,) = publisher["usage_observations"]
        assert verified(root / binding["path"], binding["sha256"]) == selected
        assert (
            verified(root / publisher["metadata_path"], publisher["metadata_sha256"])
            == files["metadata"]
        )
    else:
        record = verified(
            root / publisher["reconciliation_record_path"],
            publisher["reconciliation_record_sha256"],
        )
        verified(selected, json.loads(record.read_text())["usage_observation_sha256"])
        assert not publisher.get("usage_observations")
    return {
        **paths,
        "publisher_observation": selected,
        "publisher_metadata": files["metadata"],
    }, publisher


@pytest.mark.parametrize("facts", [True, False])
@pytest.mark.parametrize(
    ("fixed", "vary"),
    [
        ("direct_observation", "journal"),
        ("direct_metadata", "direct_observation"),
        ("publisher_observation", "publisher_metadata"),
        ("publisher_metadata", "direct_observation"),
    ],
)
def test_f07_observation_dependencies(
    sdk_replay_sources, facts, fixed, vary, tmp_path, monkeypatch
):
    db, artifacts, files = sdk_replay_sources
    paths, publisher = _sdk_bound_files(db, artifacts, files)
    if not facts:
        _drop_cursor_facts(db)
    target = paths[vary]
    original = target.read_bytes()
    paths[fixed].write_bytes(paths[fixed].read_bytes() + b" ")
    unbound = not facts and vary == "publisher_metadata" and "metadata_path" not in publisher
    limit = (
        MAX_USAGE_OBSERVATION_BYTES
        if vary.endswith("observation")
        else MAX_CURSOR_EVENTS_ARTIFACT_BYTES
    )
    reads = []
    original_open = Path.open

    def guarded_open(self, *args, **kwargs):
        if self == target:
            reads.append(self)
            raise OSError("unexpected access to oversized or unbound evidence")
        return original_open(self, *args, **kwargs)

    receipts = []
    for content in (original, original + b" ", original + b"  ", b"x" * (limit + 1), None):
        if content is None:
            target.unlink()
        else:
            target.write_bytes(content)
        with monkeypatch.context() as guard:
            if unbound or (content and len(content) > limit):
                guard.setattr(Path, "open", guarded_open)
            receipt = _preview_database(db, artifacts)
        assert not reads
        assert _cursor_implementer(receipt).classification == "conflict"
        assert receipt.fitness == "conflict"
        assert not receipt.fit_to_publish
        assert str(tmp_path) not in receipt.model_dump_json()
        assert target.name not in receipt.model_dump_json()
        receipts.append(receipt)

    if unbound:
        # The interrupted outcome pins only the observation. Its corrupt contents
        # cannot grant access to the publisher metadata in the absence of facts.
        assert all(receipt == receipts[0] for receipt in receipts)
        return
    assert len({r.input_digest for r in receipts}) == 5
    assert len({r.proposal_digest for r in receipts}) == 5
    assert [r.inventory_complete for r in receipts] == [True, True, True, False, True]
    if not facts and fixed == "publisher_metadata" and target != paths["publisher_observation"]:
        # An absent optional observation still allows the authenticated direct prefix.
        assert [_cursor_implementer(r).corrected.total_tokens for r in receipts] == [
            12,
            None,
            None,
            None,
            12,
        ]
        assert receipts[0].summary == receipts[-1].summary
        assert receipts[1].summary == receipts[2].summary == receipts[3].summary
    else:
        assert all(r.summary == receipts[0].summary for r in receipts)
    copy = tmp_path / "relocated"
    shutil.copytree(artifacts, copy)
    paged = _preview_database(db, copy, batch_size=1)
    assert paged.input_digest == receipts[-1].input_digest
    assert paged.proposal_digest == receipts[-1].proposal_digest


def _late_dependency_previews(db, artifacts, target, limit, tmp_path, monkeypatch, *, cli=False):
    original = target.read_bytes()
    reads = []
    original_open = Path.open

    def guarded_open(self, *args, **kwargs):
        if self == target:
            reads.append(self)
            raise OSError("unexpected access to oversized evidence")
        return original_open(self, *args, **kwargs)

    receipts = []
    for content in (original, original + b" ", original + b"  ", b"x" * (limit + 1), None):
        if content is None:
            target.unlink()
        else:
            target.write_bytes(content)
        with monkeypatch.context() as guard:
            if content and len(content) > limit:
                guard.setattr(Path, "open", guarded_open)
            receipt = _preview_database(db, artifacts)
            if cli:
                result = CliRunner().invoke(
                    app,
                    [
                        "scheduler",
                        "usage-recalculate",
                        "--all",
                        "--check",
                        "--batch-size",
                        "100",
                        "--output",
                        "json",
                    ],
                )
                assert result.exit_code == 0
                assert json.loads(result.stdout) == receipt.model_dump(mode="json")
        assert not reads
        assert target.name not in receipt.model_dump_json()
        assert str(tmp_path) not in receipt.model_dump_json()
        receipts.append(receipt)

    assert len({r.input_digest for r in receipts}) == 5
    assert len({r.proposal_digest for r in receipts}) == 5
    assert [r.inventory_complete for r in receipts] == [True, True, True, False, True]
    assert not receipts[3].fit_to_publish
    copy = tmp_path / "relocated"
    shutil.copytree(artifacts, copy)
    paged = _preview_database(db, copy, batch_size=1)
    assert paged.input_digest == receipts[-1].input_digest
    assert paged.proposal_digest == receipts[-1].proposal_digest
    return receipts


@pytest.mark.parametrize("sdk_replay_sources", [True], indirect=True)
def test_f07_unknown_checks_publisher_metadata(sdk_replay_sources, tmp_path, monkeypatch):
    db, artifacts, files = sdk_replay_sources
    paths, publisher = _sdk_bound_files(db, artifacts, files)
    assert publisher["metadata_path"] and publisher["metadata_sha256"]
    assert paths["publisher_metadata"] != paths["direct_metadata"]
    _drop_cursor_facts(db)
    paths["journal"].unlink()
    paths["publisher_observation"].unlink()
    receipts = _late_dependency_previews(
        db,
        artifacts,
        paths["publisher_metadata"],
        MAX_CURSOR_EVENTS_ARTIFACT_BYTES,
        tmp_path,
        monkeypatch,
        cli=True,
    )
    assert all(_cursor_implementer(r).corrected.total_tokens is None for r in receipts)
    for receipt in (receipts[0], receipts[-1]):
        assert _cursor_implementer(receipt).classification == "unknown"
        assert receipt.fitness == "ready"
        assert receipt.fit_to_publish
    for receipt in receipts[1:3]:
        assert _cursor_implementer(receipt).classification == "conflict"
        assert receipt.fitness == "conflict"
        assert not receipt.fit_to_publish
    assert receipts[3].fitness == "blocked"


@pytest.mark.parametrize("sdk_replay_sources", [True], indirect=True)
@pytest.mark.parametrize("facts", [True, False])
@pytest.mark.parametrize("fixed", ["direct_metadata", "direct_observation"])
def test_f07_conflict_checks_reconciliation_record(
    sdk_replay_sources, facts, fixed, tmp_path, monkeypatch
):
    db, artifacts, files = sdk_replay_sources
    paths, publisher = _sdk_bound_files(db, artifacts, files)
    root = run_artifact_root(artifacts, next(iter(_run_ids(db))))
    record = root / publisher["reconciliation_record_path"]
    assert (
        hashlib.sha256(record.read_bytes()).hexdigest() == publisher["reconciliation_record_sha256"]
    )
    if not facts:
        _drop_cursor_facts(db)
    paths[fixed].write_bytes(paths[fixed].read_bytes() + b" ")
    receipts = _late_dependency_previews(db, artifacts, record, 1024 * 1024, tmp_path, monkeypatch)
    for receipt in receipts:
        assert _cursor_implementer(receipt).classification == "conflict"
        assert receipt.fitness == "conflict"
        assert not receipt.fit_to_publish
        assert receipt.summary == receipts[0].summary
