"""R-01..05 isolated Codex rollout recovery, preview, and publication."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
from datetime import UTC, datetime, timedelta
from itertools import permutations
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from tests.integration.test_phase30_1_usage_ingestion import scheduler_paths as scheduler_paths
from tests.integration.test_phase30_3_database_only_restore import (
    _drive_until_blocked,
    _phase,
)
from tests.integration.test_phase31_2_failures import _with_rollouts
from tests.integration.test_phase31_3_preview import (
    _attempt_rows,
    _checkpoint,
    _downgrade_to_schema_22,
    _preview,
    _rewrite_events,
    _rewrite_stdout,
)
from tests.integration.test_phase31_4_publication import (
    _apply,
    _artifact_digest,
    _authority_digest,
    _make_historical,
)
from tests.unit.scheduler.test_phase27_2_codex_implementer import (
    IMPLEMENTER_ID,
    REVIEWER_ID,
    _run_until,
    _submit,
    _tick,
)
from tests.unit.scheduler.test_phase31_2_evidence import usage
from typer.testing import CliRunner

from ai_dev_loop.cli import app
from ai_dev_loop.dashboard.adapters.token_usage_read import token_usage_queries
from ai_dev_loop.dashboard.domain.filters import DashboardFilters
from ai_dev_loop.scheduler.application import (
    attempt_service,
    codex_rollout,
    codex_usage,
    token_usage_capture,
    usage_publication,
)
from ai_dev_loop.scheduler.application.abort import SchedulerAbortService
from ai_dev_loop.scheduler.application.contracts import SchedulerEngineError
from ai_dev_loop.scheduler.application.fake_attempt_backend import FakeAgentProcessBackend
from ai_dev_loop.scheduler.application.implementer_timeout_retry import ImplementerRetryService
from ai_dev_loop.scheduler.application.sequence_prepare import (
    SequencePrepareOptions,
    prepare_sequence,
)
from ai_dev_loop.scheduler.application.sequence_start import start_sequence
from ai_dev_loop.scheduler.application.start import start_run
from ai_dev_loop.scheduler.application.token_usage_query import (
    scheduler_sequence_usage,
    scheduler_usage,
)
from ai_dev_loop.scheduler.application.usage_publication import UsageRecalculateBarrier
from ai_dev_loop.scheduler.application.usage_recalculate import (
    parse_usage_recalculate_request,
    run_usage_recalculate,
)
from ai_dev_loop.scheduler.domain.common import payload_sha256
from ai_dev_loop.scheduler.domain.sequence import AwaitingFinalizationSequenceState
from ai_dev_loop.scheduler.infrastructure.paths import run_artifact_root
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

_RUNNER = CliRunner()
_CLOCK = "2026-10-14T12:00:00+00:00"


def _historical_anchor(invocation: dict[str, object], store: object = None) -> None:
    del invocation, store


def _historical_capture(*_args: object, **_kwargs: object) -> dict[str, object]:
    return {}


def _simulate_pre_31_2(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(attempt_service, "anchor", _historical_anchor)
    monkeypatch.setattr(codex_usage, "capture", _historical_capture)
    monkeypatch.setattr(token_usage_capture, "capture", _historical_capture)
    monkeypatch.setattr(codex_rollout, "capture", _historical_capture)


def _preview_rollouts(paths: dict[str, Path], **overrides: object):
    request = parse_usage_recalculate_request(
        all_runs=True,
        check=True,
        batch_size=int(overrides.get("batch_size", 100)),
        offset=int(overrides.get("offset", 0)),
        max_attempts=int(overrides.get("max_attempts", 100000)),
        include_codex_rollouts=True,
    )
    return run_usage_recalculate(
        request,
        db_path=paths["db_path"],
        artifact_root=paths["artifact_root"],
    )


def _apply_rollouts(paths: dict[str, Path], digest: str, **overrides: object):
    request = parse_usage_recalculate_request(
        all_runs=True,
        check=False,
        apply=True,
        expected_digest=digest,
        batch_size=int(overrides.get("batch_size", 32)),
        max_attempts=int(overrides.get("max_attempts", 100000)),
        include_codex_rollouts=True,
    )
    return run_usage_recalculate(
        request,
        db_path=paths["db_path"],
        artifact_root=paths["artifact_root"],
        barrier=overrides.get("barrier"),  # type: ignore[arg-type]
    )


def _rollout_files() -> list[Path]:
    home = Path(os.environ["CODEX_HOME"])
    return sorted(home.joinpath("sessions").rglob("rollout-*.jsonl"))


def _align_rollout_clock() -> None:
    for path in _rollout_files():
        records = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line:
                continue
            payload = json.loads(line)
            payload["timestamp"] = _CLOCK
            records.append(json.dumps(payload))
        path.write_text("\n".join(records) + "\n", encoding="utf-8")
        path.chmod(0o600)


def _build_historical_rollout_gap(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> str:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    successor = (
        ImplementerRetryService(
            tick.store, tick.artifacts, now_factory=lambda: datetime(2026, 10, 14, 12, tzinfo=UTC)
        )
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    _make_historical(scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    return successor


def _build_selected_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path) -> str:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    successor = (
        ImplementerRetryService(
            tick.store, tick.artifacts, now_factory=lambda: datetime(2026, 10, 14, 12, tzinfo=UTC)
        )
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    return successor


def _implementer_amounts(preview) -> list[int | None]:
    rows = [
        item for item in preview.attempts if item.provider == "codex" and item.role == "implementer"
    ]
    return [item.corrected.total_tokens for item in rows]


def _lineage_total(paths: dict[str, Path], run_id: str) -> int | None:
    return scheduler_usage(
        run_id, db_path=paths["db_path"], artifact_root=paths["artifact_root"]
    ).recovery_lineage.known_total_tokens


def _authoritative_stdout(paths: dict[str, Path], preview) -> Path:
    targets = [
        item
        for item in preview.attempts
        if item.provider == "codex" and item.role == "implementer" and item.source_digests
    ]
    assert targets
    target = sorted(targets, key=lambda item: (item.run_id, item.attempt_id))[0]
    rows = [
        row
        for row in _attempt_rows(paths["db_path"], target.run_id)
        if str(row["attempt_id"]) == target.attempt_id
    ]
    assert len(rows) == 1
    row = rows[0]
    run_root = run_artifact_root(paths["artifact_root"], target.run_id)
    stdout = run_root / str(row["stdout_artifact_path"])
    assert stdout.is_file()
    payload = json.loads(stdout.read_text(encoding="utf-8"))
    events_rel = payload.get("events_path")
    assert isinstance(events_rel, str) and events_rel
    events = run_root / events_rel
    assert events.is_file()
    digest = hashlib.sha256(events.read_bytes()).hexdigest()
    assert digest in target.source_digests
    assert payload.get("events_sha256") == digest
    return stdout


def test_r01_r02_check_without_flag_does_not_open_sessions(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    opened: list[str] = []
    original = codex_rollout.freeze_authenticated_rollout

    def spy(sid: str):
        opened.append(sid)
        return original(sid)

    authority = _authority_digest(scheduler_paths["db_path"])
    artifacts = _artifact_digest(scheduler_paths["artifact_root"])
    with patch(
        "ai_dev_loop.scheduler.application.codex_rollout_recovery.freeze_authenticated_rollout",
        spy,
    ):
        preview = _preview(scheduler_paths, batch_size=100)
    assert opened == []
    assert preview.algorithm_version == "history-recalculate-v1"
    assert all(item.proven is None and item.recovered is None for item in preview.attempts)
    recovered = _preview_rollouts(scheduler_paths)
    assert recovered.algorithm_version == "history-recalculate-codex-rollouts-v1"
    text = json.dumps(recovered.model_dump(mode="json"))
    assert IMPLEMENTER_ID not in text
    assert REVIEWER_ID not in text
    assert "DO-NOT-COPY-THIS" not in text
    assert str(tmp_path) not in text
    assert _authority_digest(scheduler_paths["db_path"]) == authority
    assert _artifact_digest(scheduler_paths["artifact_root"]) == artifacts
    del successor


def test_r03_recovers_failure_and_successor_increments(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    baseline = _preview(scheduler_paths, batch_size=100)
    recovered = _preview_rollouts(scheduler_paths)
    paged = _preview_rollouts(scheduler_paths, batch_size=1)
    assert recovered.proposal_digest == paged.proposal_digest
    amounts = _implementer_amounts(recovered)
    assert sorted(value for value in amounts if value is not None) == [40, 70, 100]
    implementer = [
        item
        for item in recovered.attempts
        if item.provider == "codex" and item.role == "implementer"
    ]
    proven = sum(item.proven.total_tokens or 0 for item in implementer if item.proven is not None)
    recovered_total = sum(
        item.recovered.total_tokens or 0 for item in implementer if item.recovered is not None
    )
    assert proven == 100
    assert recovered_total == 110
    assert sum(item.corrected.total_tokens or 0 for item in implementer) == 210
    assert baseline.proposal_digest != recovered.proposal_digest
    assert _lineage_total(scheduler_paths, successor) != 210
    dumped = json.dumps(recovered.model_dump(mode="json"))
    assert IMPLEMENTER_ID not in dumped
    for item in implementer:
        if item.recovered is not None and item.recovered.total_tokens:
            assert "codex_rollout_recovered" in item.diagnostics
            assert item.proven is not None
            assert item.proven.total_tokens in {None, 0}


def test_r02_foreign_and_unsafe_sources_stay_unrecovered(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
    files = _rollout_files()
    assert files
    target = files[0]
    original = target.read_bytes()
    target.write_bytes(original.replace(b'"total_tokens": 140', b'"total_tokens": 141', 1))
    target.chmod(0o600)
    mutated = _preview_rollouts(scheduler_paths)
    assert 40 not in _implementer_amounts(mutated)
    target.write_bytes(original)
    target.chmod(0o600)
    alias = target.with_name("rollout-hardlink-" + target.name)
    os.link(target, alias)
    linked = _preview_rollouts(scheduler_paths)
    diagnostics = {code for item in linked.attempts for code in item.diagnostics}
    assert diagnostics & {"codex_rollout_unsafe", "codex_rollout_unverified"}
    assert 40 not in _implementer_amounts(linked)
    alias.unlink()
    target.unlink()
    target.symlink_to(tmp_path / "missing.jsonl")
    missing = _preview_rollouts(scheduler_paths)
    assert any(
        {"codex_rollout_unsafe", "codex_rollout_missing", "codex_rollout_unverified"}
        & set(item.diagnostics)
        for item in missing.attempts
        if item.role == "implementer"
    )
    assert 40 not in _implementer_amounts(missing)


def test_r04_apply_resume_revert_and_prefix_conflict(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    preview = _preview_rollouts(scheduler_paths)
    assert preview.fit_to_publish is True
    with pytest.raises(SchedulerEngineError, match="digest"):
        _apply(scheduler_paths, preview.proposal_digest)
    with pytest.raises(Exception, match="resume cannot change"):
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id="ab" * 16,
            include_codex_rollouts=True,
        )
    with pytest.raises(UsageRecalculateBarrier, match="before_batch_commit"):
        _apply_rollouts(
            scheduler_paths,
            preview.proposal_digest,
            batch_size=1,
            barrier="before_batch_commit",
        )
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job = conn.execute(
            "SELECT job_id, status, algorithm_version FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
        public = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert job is not None
    assert job[2] == "history-recalculate-codex-rollouts-v1"
    assert public is None
    resumed = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id=str(job[0]),
            batch_size=1,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert resumed.published is True
    assert resumed.algorithm_version == "history-recalculate-codex-rollouts-v1"
    assert _lineage_total(scheduler_paths, successor) == 210
    files = _rollout_files()
    files[0].write_bytes(files[0].read_bytes() + b"\n")
    assert _lineage_total(scheduler_paths, successor) == 210
    reverted = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            revert=resumed.revision_id,
            expected_digest=preview.proposal_digest,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert reverted.mode == "revert"
    assert _lineage_total(scheduler_paths, successor) != 210


def test_r04_prefix_mutation_blocks_activation(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
    preview = _preview_rollouts(scheduler_paths)
    files = _rollout_files()
    files[0].write_bytes(files[0].read_bytes()[:-2] + b" \n")
    with pytest.raises(SchedulerEngineError):
        _apply_rollouts(scheduler_paths, preview.proposal_digest)
    store = SqliteSchedulerStore.open_readonly(scheduler_paths["db_path"])
    with store.begin_read() as conn:
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active WHERE scope='all'"
        ).fetchone()
    assert active["revision_id"] is None
    appended = _preview_rollouts(scheduler_paths)
    assert appended.proposal_digest != preview.proposal_digest


def test_r05_cli_json_restore_and_dashboard_reads(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    help_text = _RUNNER.invoke(app, ["scheduler", "usage-recalculate", "--help"])
    assert help_text.exit_code == 0
    assert "--include-codex-rollouts" in help_text.stdout
    checked = _RUNNER.invoke(
        app,
        [
            "scheduler",
            "usage-recalculate",
            "--all",
            "--check",
            "--include-codex-rollouts",
            "--output",
            "json",
        ],
    )
    assert checked.exit_code == 0, checked.stderr
    payload = json.loads(checked.stdout)
    assert payload["algorithm_version"] == "history-recalculate-codex-rollouts-v1"
    assert IMPLEMENTER_ID not in checked.stdout
    preview = _preview_rollouts(scheduler_paths)
    applied = _RUNNER.invoke(
        app,
        [
            "scheduler",
            "usage-recalculate",
            "--all",
            "--apply",
            "--include-codex-rollouts",
            "--expected-digest",
            preview.proposal_digest,
            "--output",
            "json",
        ],
    )
    assert applied.exit_code == 0, applied.stderr
    published = json.loads(applied.stdout)
    assert published["published"] is True
    backup = tmp_path / "restore"
    backup.mkdir()
    with sqlite3.connect(scheduler_paths["db_path"]) as source:
        source.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        target = sqlite3.connect(backup / "engine.sqlite3")
        try:
            source.backup(target)
        finally:
            target.close()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "hidden-codex"))
    restored = scheduler_usage(
        successor,
        db_path=backup / "engine.sqlite3",
        artifact_root=tmp_path / "missing-artifacts",
    )
    assert restored.recovery_lineage.known_total_tokens == 210
    with sqlite3.connect(backup / "engine.sqlite3") as conn:
        published = [
            json.loads(row[0])
            for row in conn.execute(
                "SELECT contribution_payload FROM scheduler_usage_publication_items WHERE contribution_payload IS NOT NULL"
            )
        ]
    recovered = [
        item["normalized"]
        for item in published
        if item["normalized"]["total_tokens"] in {40, 70, 100}
        and item["normalized"]["output_total"] == 0
    ]
    assert sorted(item["total_tokens"] for item in recovered) == [40, 70, 100]
    assert sum(item["input_total"] for item in recovered) == 210
    assert sum(item["output_total"] for item in recovered) == 0
    with sqlite3.connect(backup / "engine.sqlite3") as conn:
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active WHERE scope='all'"
        ).fetchone()[0]
        algorithm = conn.execute(
            "SELECT algorithm_version FROM scheduler_usage_publication_versions WHERE revision_id = ?",
            (active,),
        ).fetchone()[0]
    assert active
    assert algorithm == "history-recalculate-codex-rollouts-v1"
    start = datetime(2026, 10, 14, 12, tzinfo=UTC)
    filters = DashboardFilters.parse(
        from_value=(start - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        to_value=(start + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        time_zone="UTC",
    )
    dashboard = token_usage_queries(
        db_path=backup / "engine.sqlite3",
        artifact_root=tmp_path / "missing-artifacts",
    ).query(filters, successor)
    assert dashboard.source.known_total_tokens == 70
    lineage = token_usage_queries(
        db_path=backup / "engine.sqlite3",
        artifact_root=tmp_path / "missing-artifacts",
    ).query(filters, None)
    assert lineage.source.known_total_tokens == 210
    text = _RUNNER.invoke(
        app,
        ["scheduler", "usage-recalculate", "--all", "--check", "--include-codex-rollouts"],
    )
    assert text.exit_code == 0
    assert "proven=" in text.stdout
    assert "recovered=" in text.stdout
    assert IMPLEMENTER_ID not in text.stdout
    assert payload["attempts"]
    proven = sum(
        (item.get("proven") or {}).get("total_tokens") or 0
        for item in payload["attempts"]
        if item.get("role") == "implementer"
    )
    recovered_total = sum(
        (item.get("recovered") or {}).get("total_tokens") or 0
        for item in payload["attempts"]
        if item.get("role") == "implementer"
    )
    assert proven == 100
    assert recovered_total == 110


def _append_next_day_task(path: Path) -> None:
    record = {
        "type": "event_msg",
        "timestamp": "2026-10-15T12:00:00+00:00",
        "payload": {"type": "task_started", "turn_id": "next-day"},
    }
    path.write_text(path.read_text(encoding="utf-8") + json.dumps(record) + "\n", encoding="utf-8")
    path.chmod(0o600)


def test_r04_append_preserves_digest_and_mode_mismatch(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
    preview = _preview_rollouts(scheduler_paths)
    files = _rollout_files()
    _append_next_day_task(files[0])
    again = _preview_rollouts(scheduler_paths)
    assert again.proposal_digest == preview.proposal_digest
    with pytest.raises(UsageRecalculateBarrier, match="before_batch_commit"):
        _apply_rollouts(
            scheduler_paths,
            preview.proposal_digest,
            batch_size=1,
            barrier="before_batch_commit",
        )
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job = conn.execute(
            "SELECT job_id, status, algorithm_version FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
    assert job is not None
    assert job[1] in {"running", "stopped"}
    with pytest.raises(SchedulerEngineError, match="algorithm"):
        _apply(scheduler_paths, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        preserved = conn.execute(
            "SELECT status, algorithm_version FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
    assert preserved[0] in {"running", "stopped"}
    assert preserved[1] == "history-recalculate-codex-rollouts-v1"
    _append_next_day_task(files[0])
    resumed = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id=str(job[0]),
            batch_size=1,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert resumed.published is True
    replay = _apply_rollouts(scheduler_paths, preview.proposal_digest)
    assert replay.published is True
    with pytest.raises(SchedulerEngineError, match="algorithm"):
        _apply(scheduler_paths, preview.proposal_digest)


def _pause_barrier(monkeypatch, name: str) -> tuple[threading.Event, threading.Event]:
    paused = threading.Event()
    release = threading.Event()
    original = usage_publication._maybe_barrier
    hits = {"count": 0}

    def wait_barrier(store, current: str) -> None:
        if current == name:
            hits["count"] += 1
            if hits["count"] == 1:
                paused.set()
                assert release.wait(timeout=30)
                return
        original(store, current)

    monkeypatch.setattr(usage_publication, "_maybe_barrier", wait_barrier)
    return paused, release


def test_r04_activation_mutation_and_writer_competition(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    preview = _preview_rollouts(scheduler_paths)
    paused, release = _pause_barrier(monkeypatch, "before_activate")
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _apply_rollouts(scheduler_paths, preview.proposal_digest)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=writer)
    worker.start()
    assert paused.wait(timeout=30)
    files = _rollout_files()
    files[0].write_bytes(files[0].read_bytes()[:-2] + b" \n")
    files[0].chmod(0o600)
    with pytest.raises(SchedulerEngineError, match="writer"):
        _apply_rollouts(scheduler_paths, preview.proposal_digest)
    release.set()
    worker.join(timeout=60)
    assert errors
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        status = conn.execute("SELECT status FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert status == "conflict"
    assert active is None
    assert _lineage_total(scheduler_paths, successor) != 210
    del tmp_path


def test_r06_selected_unknown_and_reviewer_quota_keep_selection(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_selected_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        remaining = conn.execute("SELECT COUNT(*) FROM scheduler_codex_usage_active").fetchone()[0]
    assert remaining >= 1
    preview = _preview_rollouts(scheduler_paths)
    assert sorted(
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.corrected.total_tokens is not None
    ) == [40, 70, 100]
    applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
    assert applied.published is True
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        after = conn.execute("SELECT COUNT(*) FROM scheduler_codex_usage_active").fetchone()[0]
    assert after == remaining
    assert _lineage_total(scheduler_paths, successor) == 210


def test_r03_selected_reviewer_quota_thirty_three(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "REVIEW", [33])
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "usage_limit")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, run, "waiting_codex_capacity")
    _checkpoint(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        selected = conn.execute("SELECT COUNT(*) FROM scheduler_codex_usage_active").fetchone()[0]
    assert selected >= 1
    preview = _preview_rollouts(scheduler_paths)
    reviewer = [item for item in preview.attempts if item.role == "reviewer"]
    assert any(item.corrected.total_tokens == 33 for item in reviewer)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        assert (
            conn.execute("SELECT COUNT(*) FROM scheduler_codex_usage_active").fetchone()[0]
            == selected
        )


def test_r01_live_missing_source_records_diagnostic(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    home = tmp_path / "private-codex"
    home.mkdir(mode=0o700)
    (home / "sessions").mkdir(mode=0o700)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "impl.txt")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, run, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview(scheduler_paths, batch_size=100)
    diagnostics = {code for item in preview.attempts for code in item.diagnostics}
    missing = {code for item in preview.attempts for code in item.missing_evidence}
    assert "codex_rollout_missing" in diagnostics | missing
    del fake_clis


def _diagnostics(preview) -> set[str]:
    return {code for item in preview.attempts for code in item.diagnostics} | {
        code for item in preview.attempts for code in item.missing_evidence
    }


def test_f02_contradictory_stdout_does_not_implicit_match(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    executable = fake_clis["bin_dir"] / "codex"
    executable.write_text(
        executable.read_text().replace(
            'print(json.dumps(dict(type="turn.started",**({"turn_id":turn} if os.environ.get("OPEN_FAILURE") or os.environ.get("EXPLICIT_TURN") else {}))),flush=True)',
            'print(json.dumps(dict(type="turn.started",turn_id="stdout-a")),flush=True); '
            'print(json.dumps(dict(type="turn.started",turn_id="stdout-b")),flush=True)',
        ),
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: datetime.now(UTC))
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    _make_historical(scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    recovered = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.recovered and item.recovered.total_tokens
    ]
    assert 40 not in recovered
    assert "codex_rollout_ambiguous" in _diagnostics(preview)


def test_f03_foreign_gap_preview_and_publication(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    files = _rollout_files()
    target = next(path for path in files if IMPLEMENTER_ID in path.name)
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten = []
    inserted = False
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if (
            not inserted
            and payload.get("type") == "task_started"
            and payload.get("turn_id") == "turn-2"
        ):
            rewritten.extend(
                [
                    {
                        "type": "event_msg",
                        "timestamp": _CLOCK,
                        "payload": {"type": "task_started", "turn_id": "foreign"},
                    },
                    {
                        "type": "turn_context",
                        "timestamp": _CLOCK,
                        "payload": {"model": "other", "turn_id": "foreign"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": _CLOCK,
                        "payload": {
                            "type": "token_count",
                            "info": {"total_token_usage": usage(180)},
                        },
                    },
                    {
                        "type": "event_msg",
                        "timestamp": _CLOCK,
                        "payload": {"type": "task_complete", "turn_id": "foreign"},
                    },
                ]
            )
            inserted = True
        if (
            payload.get("type") == "token_count"
            and payload.get("info", {}).get("total_token_usage", {}).get("total_tokens") == 210
        ):
            continue
        rewritten.append(record)
    target.write_text("\n".join(json.dumps(item) for item in rewritten) + "\n", encoding="utf-8")
    target.chmod(0o600)
    preview = _preview_rollouts(scheduler_paths)
    successor_rows = [
        item for item in preview.attempts if item.run_id == successor and item.role == "implementer"
    ]
    assert successor_rows
    assert successor_rows[0].corrected.total_tokens != 70
    assert 70 not in _implementer_amounts(preview)
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
    report = scheduler_usage(
        successor,
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert report.direct.known_total_tokens != 70
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        published = [
            json.loads(row[0])["normalized"]["total_tokens"]
            for row in conn.execute(
                "SELECT contribution_payload FROM scheduler_usage_publication_items WHERE contribution_payload IS NOT NULL"
            )
        ]
    assert 70 not in published


def test_f06_selected_conflict_does_not_publish_disputed_increment(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_selected_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        before_selection = conn.execute(
            "SELECT attempt_id, revision_id FROM scheduler_codex_usage_active ORDER BY attempt_id"
        ).fetchall()
        before_facts = conn.execute(
            "SELECT logical_attempt_id, fact_payload FROM scheduler_usage_attempt_facts ORDER BY logical_attempt_id"
        ).fetchall()
    files = _rollout_files()
    target = next(path for path in files if IMPLEMENTER_ID in path.name)
    target.write_bytes(
        target.read_bytes().replace(
            b'"input_tokens": 210, "output_tokens": 0, "total_tokens": 210',
            b'"input_tokens": 220, "output_tokens": 0, "total_tokens": 220',
        )
    )
    target.chmod(0o600)
    preview = _preview_rollouts(scheduler_paths)
    disputed = [
        item for item in preview.attempts if item.run_id == successor and item.role == "implementer"
    ]
    assert disputed
    assert disputed[0].classification == "conflict" or disputed[0].corrected.total_tokens != 70, (
        disputed[0].classification,
        disputed[0].corrected.total_tokens,
        disputed[0].diagnostics,
        b'"total_tokens": 220' in target.read_bytes(),
        target.read_bytes()[-220:],
    )
    if preview.fit_to_publish:
        with pytest.raises(SchedulerEngineError):
            _apply_rollouts(scheduler_paths, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        after_selection = conn.execute(
            "SELECT attempt_id, revision_id FROM scheduler_codex_usage_active ORDER BY attempt_id"
        ).fetchall()
        after_facts = conn.execute(
            "SELECT logical_attempt_id, fact_payload FROM scheduler_usage_attempt_facts ORDER BY logical_attempt_id"
        ).fetchall()
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert after_selection == before_selection
    assert after_facts == before_facts
    assert active is None


def test_f10_recovered_zero_keeps_measured_provenance(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 100])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("LAST_USAGE", "0")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, source, "completed", limit=160)
    _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    _make_historical(scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    zeros = [
        item
        for item in preview.attempts
        if item.role == "implementer"
        and item.recovered is not None
        and item.recovered.total_tokens == 0
    ]
    assert zeros
    assert all("codex_rollout_recovered" in item.diagnostics for item in zeros)
    text = _RUNNER.invoke(
        app,
        ["scheduler", "usage-recalculate", "--all", "--check", "--include-codex-rollouts"],
    )
    assert text.exit_code == 0
    assert "recovered=total=0" in text.stdout
    payload = json.loads(
        _RUNNER.invoke(
            app,
            [
                "scheduler",
                "usage-recalculate",
                "--all",
                "--check",
                "--include-codex-rollouts",
                "--output",
                "json",
            ],
        ).stdout
    )
    assert any(
        (item.get("recovered") or {}).get("total_tokens") == 0
        for item in payload["attempts"]
        if item.get("role") == "implementer"
    )


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
def test_f11_genuine_bootstrap_malformed_rollout(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role: str
) -> None:
    totals = [100] if role == "IMPLEMENTER" else [33]
    _with_rollouts(fake_clis, monkeypatch, tmp_path, role, totals)
    executable = fake_clis["bin_dir"] / "codex"
    executable.write_text(
        executable.read_text().replace(
            'if counter and os.environ.get("TRUNCATED_TAIL"):',
            'if os.environ.get("TRUNCATED_TAIL"):',
        ),
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("TRUNCATED_TAIL", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "impl.txt")
    monkeypatch.setenv(
        "FAKE_CODEX_" + role + "_USAGE_SEQUENCE_JSON",
        json.dumps([usage(totals[0])]),
    )
    if role == "REVIEW":
        monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    _run_until(tick, run, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    role_name = "implementer" if role == "IMPLEMENTER" else "reviewer"
    rows = [item for item in preview.attempts if item.role == role_name]
    assert rows
    diagnostics = {code for item in rows for code in item.diagnostics} | {
        code for item in rows for code in item.missing_evidence
    }
    assert "codex_rollout_corrupt" in diagnostics
    assert any(
        item.original.total_tokens == totals[0]
        or item.observed_cumulative.total_tokens == totals[0]
        for item in rows
    )


def test_f13_marker_free_preview_and_publication(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=lambda: datetime.now(UTC),
    )
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: datetime.now(UTC))
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    _make_historical(scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    amounts = sorted(value for value in _implementer_amounts(preview) if value is not None)
    assert amounts == [40, 70, 100]
    applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
    assert applied.published is True
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f15_malformed_receipt_algorithm_is_bounded(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
    preview = _preview_rollouts(scheduler_paths)
    applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
    assert applied.published is True
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        payload = json.loads(
            conn.execute(
                "SELECT payload FROM scheduler_usage_publication_receipts WHERE action='publish'"
            ).fetchone()[0]
        )
        original = json.dumps(payload)
        for malformed in ([], {"bad": True}):
            payload["algorithm_version"] = malformed
            conn.execute(
                "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action='publish'",
                (json.dumps(payload),),
            )
            conn.commit()
            with pytest.raises(SchedulerEngineError) as raised:
                _apply_rollouts(scheduler_paths, preview.proposal_digest)
            assert raised.value.kind.value in {"corruption", "conflict"}
            assert not isinstance(raised.value.__cause__, TypeError)
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action='publish'",
            (original,),
        )
        conn.commit()
    replay = _apply_rollouts(scheduler_paths, preview.proposal_digest)
    assert replay.published is True
    with pytest.raises(SchedulerEngineError, match="algorithm"):
        _apply(scheduler_paths, preview.proposal_digest)


def test_f17_anchored_prefix_rewrite_blocks_successor_recovery(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: datetime.now(UTC))
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    compatible = _preview_rollouts(scheduler_paths)
    assert sorted(value for value in _implementer_amounts(compatible) if value is not None) == [
        40,
        70,
        100,
    ]
    files = _rollout_files()
    target = next(path for path in files if IMPLEMENTER_ID in path.name)
    original = target.read_bytes()
    records = [json.loads(line) for line in original.decode("utf-8").splitlines() if line]
    rewritten = []
    inserted = False
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        usage_total = (
            payload.get("info", {}).get("total_token_usage", {}).get("total_tokens")
            if isinstance(payload.get("info"), dict)
            else None
        )
        if usage_total == 140:
            continue
        rewritten.append(record)
        if (
            not inserted
            and payload.get("type") == "task_complete"
            and payload.get("turn_id") == "turn-1"
        ):
            rewritten.append(
                {
                    "type": "event_msg",
                    "timestamp": record.get("timestamp"),
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": usage(180)},
                    },
                }
            )
            inserted = True
    if rewritten:
        rewritten[0] = {**rewritten[0], "rewritten": True}
    target.write_text("\n".join(json.dumps(item) for item in rewritten) + "\n", encoding="utf-8")
    target.chmod(0o600)
    preview = _preview_rollouts(scheduler_paths)
    amounts = _implementer_amounts(preview)
    assert 70 not in amounts
    assert 30 not in amounts
    proven = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.corrected.total_tokens == 100
    ]
    assert proven
    target.write_bytes(original)
    target.chmod(0o600)
    intact = _preview_rollouts(scheduler_paths)
    assert sorted(value for value in _implementer_amounts(intact) if value is not None) == [
        40,
        70,
        100,
    ]
    target.write_bytes(original[:20] + original[21:])
    target.chmod(0o600)
    truncated = _preview_rollouts(scheduler_paths)
    assert 70 not in _implementer_amounts(truncated)
    target.write_bytes(original)
    target.chmod(0o600)
    _append_next_day_task(target)
    appended = _preview_rollouts(scheduler_paths)
    assert 100 in _implementer_amounts(appended)
    _make_historical(scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    historical = _preview_rollouts(scheduler_paths)
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten_records = []
    inserted = False
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        usage_total = (
            payload.get("info", {}).get("total_token_usage", {}).get("total_tokens")
            if isinstance(payload.get("info"), dict)
            else None
        )
        if usage_total == 140:
            continue
        rewritten_records.append(record)
        if (
            not inserted
            and payload.get("type") == "task_complete"
            and payload.get("turn_id") == "turn-1"
        ):
            rewritten_records.append(
                {
                    "type": "event_msg",
                    "timestamp": record.get("timestamp"),
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": usage(140)},
                    },
                }
            )
            inserted = True
    if rewritten_records:
        rewritten_records[0] = {**rewritten_records[0], "rewritten": True}
    target.write_text(
        "\n".join(json.dumps(item) for item in rewritten_records) + "\n", encoding="utf-8"
    )
    target.chmod(0o600)
    rewritten = _preview_rollouts(scheduler_paths)
    assert 70 not in _implementer_amounts(rewritten)
    assert 30 not in _implementer_amounts(rewritten)
    del historical


def test_r03_final_consecutive_failures_and_cancellation(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    _make_historical(scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    final = _preview_rollouts(scheduler_paths)
    assert 40 in _implementer_amounts(final)

    (tmp_path / "codex_implementer_counter.txt").write_text("0", encoding="utf-8")
    (tmp_path / "codex_review_counter.txt").write_text("0", encoding="utf-8")
    monkeypatch.setenv("TOTALS", json.dumps([100, 140, 180, 210]))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SESSION_ID", "019def00-0000-0000-0000-0000000000c1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(
        git_repo, scheduler_paths, resubmission_id="11111111-1111-1111-1111-111111111111"
    )
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    blocked = _drive_until_blocked(tick, source)
    first = (
        ImplementerRetryService(
            tick.store, tick.artifacts, now_factory=lambda: datetime(2026, 10, 14, 12, tzinfo=UTC)
        )
        .retry(source, force=True)
        .run_id
    )
    blocked = _drive_until_blocked(tick, first)
    successor = (
        ImplementerRetryService(
            tick.store, tick.artifacts, now_factory=lambda: datetime(2026, 10, 14, 12, tzinfo=UTC)
        )
        .retry(first, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    consecutive = _preview_rollouts(scheduler_paths)
    consecutive_amounts = [
        item.corrected.total_tokens
        for item in consecutive.attempts
        if item.role == "implementer" and item.run_id in {source, first, successor}
    ]
    amounts = [value for value in consecutive_amounts if value is not None]
    assert amounts.count(40) >= 2
    assert 30 in amounts

    (tmp_path / "codex_implementer_counter.txt").write_text("0", encoding="utf-8")
    (tmp_path / "codex_review_counter.txt").write_text("0", encoding="utf-8")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SESSION_ID", "019def00-0000-0000-0000-0000000000c2")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([usage(100)]))
    run = _submit(git_repo, scheduler_paths, resubmission_id="22222222-2222-2222-2222-222222222222")
    start_run(run, db_path=scheduler_paths["db_path"])
    backend = FakeAgentProcessBackend()
    tick = _tick(git_repo, scheduler_paths, backend=backend)
    for _ in range(40):
        tick.run_once()
        with sqlite3.connect(scheduler_paths["db_path"]) as conn:
            started = conn.execute(
                "SELECT COUNT(*) FROM scheduler_attempts WHERE run_id = ?",
                (run,),
            ).fetchone()[0]
        if started:
            break
    SchedulerAbortService(tick.store, backend, artifacts=tick.artifacts).abort_run(run)
    _checkpoint(scheduler_paths["db_path"])
    cancelled = _preview_rollouts(scheduler_paths)
    cancelled_rows = [item for item in cancelled.attempts if item.run_id == run]
    assert cancelled_rows
    cancelled_attempt = next(item for item in cancelled_rows if item.role == "implementer")
    assert cancelled_attempt.classification == "unknown"
    assert cancelled_attempt.original.total_tokens is None
    assert cancelled_attempt.corrected.total_tokens is None
    assert cancelled_attempt.recovered is not None
    assert cancelled_attempt.recovered.total_tokens is None
    assert cancelled_attempt.diagnostics == ("codex_session_unverified",)
    assert cancelled_attempt.missing_evidence == (
        "attempt_evidence_unavailable",
        "codex_session_unverified",
    )
    assert cancelled_attempt.exclusion_causes == ("codex_session_unverified",)
    del blocked


def test_r05_rollout_sequence_accounting(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([usage(100)]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON", json.dumps([usage(33)]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings,no_findings")
    executable = fake_clis["bin_dir"] / "codex"
    executable.write_text(
        executable.read_text().replace(
            'model="gpt-5.5" if is_implementer else "gpt-5.6-sol"',
            'model="gpt-5.6-sol"',
        ),
        encoding="utf-8",
    )
    executable.chmod(0o755)
    manifest = git_repo / "recovery-sequence.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "schema_version": 3,
                "name": "recovery sequence",
                "short_name": "Recovery sequence",
                "phases": [
                    _phase("phase-one", "Phase one", commit=True),
                    _phase("phase-two", "Phase two", commit=False),
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    prepared = prepare_sequence(
        SequencePrepareOptions(
            repo_path=git_repo,
            manifest_path=manifest,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
    )
    start_sequence(prepared.sequence_id, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    state = None
    seen_ordinal = 0
    for _ in range(480):
        with tick.store.begin_read() as conn:
            state = tick.store.load_validated_sequence_state(conn, prepared.sequence_id)
        ordinal = getattr(state, "current_ordinal", 1)
        if ordinal != seen_ordinal:
            seen_ordinal = ordinal
            (tmp_path / "codex_implementer_counter.txt").write_text("0", encoding="utf-8")
            (tmp_path / "codex_review_counter.txt").write_text("0", encoding="utf-8")
            monkeypatch.setenv("TOTALS", json.dumps([100]))
            monkeypatch.setenv(
                "FAKE_CODEX_IMPLEMENTER_SESSION_ID",
                f"019def00-0000-0000-0000-{ordinal:012x}",
            )
            monkeypatch.setenv(
                "FAKE_CODEX_REVIEWER_SESSION_ID",
                f"019def00-0000-0000-0001-{ordinal:012x}",
            )
            monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", f"recovery-phase-{ordinal}.txt")
        tick.run_once()
        with tick.store.begin_read() as conn:
            state = tick.store.load_validated_sequence_state(conn, prepared.sequence_id)
        if isinstance(state, AwaitingFinalizationSequenceState):
            break
    assert isinstance(state, AwaitingFinalizationSequenceState)
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    sequence_rows = [item for item in preview.attempts if item.sequence_id == prepared.sequence_id]
    assert sequence_rows
    implementer = [
        item.corrected.total_tokens
        for item in sequence_rows
        if item.role == "implementer" and item.corrected.total_tokens is not None
    ]
    reviewer = [
        item.corrected.total_tokens
        for item in sequence_rows
        if item.role == "reviewer" and item.corrected.total_tokens is not None
    ]
    assert implementer == [100, 100]
    assert reviewer == [33, 33]
    applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
    assert applied.published is True
    report = scheduler_sequence_usage(
        prepared.sequence_id,
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert report.sequence.scope == "sequence"
    assert report.sequence.known_total_tokens == 266
    assert report.sequence.coverage in {"complete", "partial"}
    text = _RUNNER.invoke(
        app,
        ["scheduler", "usage-recalculate", "--all", "--check", "--include-codex-rollouts"],
    )
    assert text.exit_code == 0
    assert prepared.sequence_id[:8] in text.stdout or "sequence=" in text.stdout
    del tmp_path
    del fake_clis


DECOY_ID = "019def00-0000-0000-0000-0000000000dd"


def _spy_rollout_opens(monkeypatch) -> tuple[list[str], list[int]]:
    opened: list[str] = []
    reads: list[int] = []
    original_open = codex_rollout._rollout_fd
    original_prefix = codex_rollout._prefix

    def spy_open(stack, sid, deadline):
        opened.append(sid)
        return original_open(stack, sid, deadline)

    def spy_prefix(fd, deadline, size, *, allow_tail=False):
        reads.append(size)
        return original_prefix(fd, deadline, size, allow_tail=allow_tail)

    monkeypatch.setattr(codex_rollout, "_rollout_fd", spy_open)
    monkeypatch.setattr(codex_rollout, "_prefix", spy_prefix)
    return opened, reads


def test_f01_revalidation_requires_authenticated_identity(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_selected_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    decoy = Path(os.environ["CODEX_HOME"]) / "sessions" / f"rollout-synthetic-{DECOY_ID}.jsonl"
    decoy.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": DECOY_ID}}) + "\n",
        encoding="utf-8",
    )
    decoy.chmod(0o600)
    hidden = tmp_path / "hidden-artifacts"
    shutil.move(scheduler_paths["artifact_root"], hidden)
    scheduler_paths["artifact_root"].mkdir()
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        for run_id, payload in conn.execute(
            "SELECT run_id, state_payload FROM scheduler_runs"
        ).fetchall():
            state = json.loads(payload)
            checkpoint = state.setdefault("codex", {})
            if isinstance(checkpoint, dict):
                checkpoint["implementer_session_id"] = DECOY_ID
            rewritten = json.dumps(state)
            conn.execute(
                "UPDATE scheduler_runs SET state_payload = ?, state_payload_sha256 = ? WHERE run_id = ?",
                (rewritten, payload_sha256(rewritten), run_id),
            )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    opened, reads = _spy_rollout_opens(monkeypatch)
    preview = _preview_rollouts(scheduler_paths)
    assert opened == []
    assert reads == []
    assert DECOY_ID not in opened
    if preview.fit_to_publish:
        _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert opened == []
        assert reads == []
        assert DECOY_ID not in opened
    del successor


def test_f02_selected_ambiguous_successor_does_not_publish_seventy(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    executable = fake_clis["bin_dir"] / "codex"
    executable.write_text(
        executable.read_text().replace(
            'print(json.dumps(dict(type="turn.started",**({"turn_id":turn} if os.environ.get("OPEN_FAILURE") or os.environ.get("EXPLICIT_TURN") else {}))),flush=True)',
            'print(json.dumps(dict(type="turn.started",turn_id="stdout-a")),flush=True); '
            'print(json.dumps(dict(type="turn.started",turn_id="stdout-b")),flush=True)',
        ),
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: datetime.now(UTC))
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    successor_rows = [
        item for item in preview.attempts if item.run_id == successor and item.role == "implementer"
    ]
    assert successor_rows
    assert successor_rows[0].corrected.total_tokens != 70
    assert "codex_rollout_ambiguous" in _diagnostics(preview)
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            successor,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.direct.known_total_tokens != 70
    del blocked


def test_f03_selected_foreign_gap_does_not_publish_seventy(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_selected_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    files = _rollout_files()
    target = next(path for path in files if IMPLEMENTER_ID in path.name)
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten = []
    inserted = False
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if (
            not inserted
            and payload.get("type") == "task_started"
            and payload.get("turn_id") == "turn-2"
        ):
            rewritten.extend(
                [
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_started", "turn_id": "foreign"},
                    },
                    {
                        "type": "turn_context",
                        "timestamp": record.get("timestamp"),
                        "payload": {"model": "other", "turn_id": "foreign"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {
                            "type": "token_count",
                            "info": {"total_token_usage": usage(180)},
                        },
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_complete", "turn_id": "foreign"},
                    },
                ]
            )
            inserted = True
        if (
            payload.get("type") == "token_count"
            and payload.get("info", {}).get("total_token_usage", {}).get("total_tokens") == 210
        ):
            continue
        rewritten.append(record)
    target.write_text("\n".join(json.dumps(item) for item in rewritten) + "\n", encoding="utf-8")
    target.chmod(0o600)
    preview = _preview_rollouts(scheduler_paths)
    successor_rows = [
        item for item in preview.attempts if item.run_id == successor and item.role == "implementer"
    ]
    assert successor_rows
    assert successor_rows[0].corrected.total_tokens != 70
    assert 70 not in _implementer_amounts(preview)
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
    report = scheduler_usage(
        successor,
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert report.direct.known_total_tokens != 70
    assert report.recovery_lineage.known_total_tokens != 210


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("aborted", [False, True])
def test_f03_unclosed_failure_keeps_successor_partial(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool, aborted: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 150, 210])
    executable = fake_clis["bin_dir"] / "codex"
    original = executable.read_text()
    needle = 'emit("event_msg",type="task_complete",turn_id=turn)'
    assert original.count(needle) == 1
    executable.write_text(
        original.replace(
            needle,
            needle
            + '\n            if counter==1 and os.environ.get("ABORT_FAILURE"):\n'
            + '                emit("event_msg",type="turn_aborted",turn_id=turn)',
            1,
        ),
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("OPEN_FAILURE", "1")
    if aborted:
        monkeypatch.setenv("ABORT_FAILURE", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = (
        _tick(git_repo, scheduler_paths)
        if historical
        else _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    )
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    successor = (
        ImplementerRetryService(
            tick.store,
            tick.artifacts,
            now_factory=(
                (lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
                if historical
                else (lambda: datetime.now(UTC))
            ),
        )
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
        _checkpoint(scheduler_paths["db_path"])
        _make_historical(scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    successor_rows = [
        item for item in preview.attempts if item.run_id == successor and item.role == "implementer"
    ]
    assert successor_rows
    assert 60 in [item.corrected.total_tokens for item in successor_rows]
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            successor,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.direct.known_total_tokens == 60
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f17_rewritten_sealed_cache_does_not_publish_new_facts(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    executable = fake_clis["bin_dir"] / "codex"
    executable.write_text(
        executable.read_text().replace(
            'endpoint=json.loads(os.environ["LOCAL_COUNTERS"])[counter] if os.environ.get("LOCAL_COUNTERS") else dict(input_tokens=value,output_tokens=0,total_tokens=value)',
            'endpoint=json.loads(os.environ["LOCAL_COUNTERS"])[counter] if os.environ.get("LOCAL_COUNTERS") else dict(input_tokens=value,output_tokens=0,total_tokens=value)\n'
            "            if value==100:\n"
            '                endpoint["cached_input_tokens"]=10\n'
            "            elif value==140:\n"
            '                endpoint["cached_input_tokens"]=20',
        ),
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: datetime.now(UTC))
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    files = _rollout_files()
    target = next(path for path in files if IMPLEMENTER_ID in path.name)
    original = target.read_bytes()
    records = [json.loads(line) for line in original.decode("utf-8").splitlines() if line]
    rewritten = []
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        info = payload.get("info") if isinstance(payload.get("info"), dict) else None
        if (
            isinstance(info, dict)
            and isinstance(info.get("total_token_usage"), dict)
            and info["total_token_usage"].get("total_tokens") == 210
        ):
            info["total_token_usage"]["cached_input_tokens"] = 50
        rewritten.append(record)
    target.write_text("\n".join(json.dumps(item) for item in rewritten) + "\n", encoding="utf-8")
    target.chmod(0o600)
    preview = _preview_rollouts(scheduler_paths)
    caches = [
        item.corrected.cache_read
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == successor
    ]
    assert 30 not in caches
    failed = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == source
    ]
    assert 40 in failed
    target.write_bytes(original)
    target.chmod(0o600)
    intact = _preview_rollouts(scheduler_paths)
    assert 100 in _implementer_amounts(intact)
    del blocked


def test_f18_preview_bounds_session_walks(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _build_selected_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
    opened, _reads = _spy_rollout_opens(monkeypatch)
    preview = _preview_rollouts(scheduler_paths)
    first = list(opened)
    implementer_attempts = [
        item for item in preview.attempts if item.role == "implementer" and item.provider == "codex"
    ]
    assert len(implementer_attempts) >= 3
    assert first.count(IMPLEMENTER_ID) <= 3
    assert first.count(REVIEWER_ID) <= 2
    assert len(first) <= 5
    opened.clear()
    _preview_rollouts(scheduler_paths)
    assert opened == first


def test_f19_per_turn_preview_and_publication(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: datetime.now(UTC))
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    amounts = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.corrected.total_tokens is not None
    ]
    assert 100 in amounts
    assert 70 in amounts
    assert all(
        "codex_rollout_conflict" not in item.diagnostics
        for item in preview.attempts
        if item.role == "implementer"
    )
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
    _make_historical(scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    historical = _preview_rollouts(scheduler_paths)
    historical_amounts = [
        item.corrected.total_tokens
        for item in historical.attempts
        if item.role == "implementer" and item.corrected.total_tokens is not None
    ]
    assert 100 in historical_amounts
    assert 70 in historical_amounts
    if historical.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, historical.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            successor,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.direct.known_total_tokens == 70
    del blocked


def test_f20_unflagged_v1_resume_keeps_proposal(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_selected_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    monkeypatch.setenv("TRUNCATED_TAIL", "1")
    preview = _preview(scheduler_paths, batch_size=100)
    flagged = _preview_rollouts(scheduler_paths)
    unflagged_missing = {code for item in preview.attempts for code in item.missing_evidence}
    flagged_missing = {code for item in flagged.attempts for code in item.missing_evidence}
    assert preview.algorithm_version == "history-recalculate-v1"
    assert "codex_rollout_unverified" not in unflagged_missing
    assert "codex_rollout_missing" not in unflagged_missing
    assert "codex_rollout_unverified" in flagged_missing
    with pytest.raises(UsageRecalculateBarrier, match="before_batch_commit"):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=True,
                check=False,
                apply=True,
                expected_digest=preview.proposal_digest,
                batch_size=1,
                max_attempts=100000,
            ),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
            barrier="before_batch_commit",
        )
    _checkpoint(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        stored = conn.execute(
            "SELECT proposal_digest, input_digest FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
    assert stored[0] == preview.proposal_digest
    assert stored[1] == preview.input_digest
    again = _preview(scheduler_paths, batch_size=100)
    assert again.proposal_digest == preview.proposal_digest
    assert again.input_digest == preview.input_digest
    mutated_db = tmp_path / "mutated-engine.sqlite3"
    mutated_artifacts = tmp_path / "mutated-artifacts"
    shutil.copy2(scheduler_paths["db_path"], mutated_db)
    shutil.copytree(scheduler_paths["artifact_root"], mutated_artifacts)
    mutated_paths = {"db_path": mutated_db, "artifact_root": mutated_artifacts}
    mutated_path = _authoritative_stdout(mutated_paths, preview)
    mutated_path.write_bytes(mutated_path.read_bytes() + b" ")
    with pytest.raises(SchedulerEngineError):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                resume_job_id=str(job_id),
                batch_size=1,
                max_attempts=100000,
            ),
            db_path=mutated_db,
            artifact_root=mutated_artifacts,
        )
    with sqlite3.connect(mutated_db) as conn:
        mutated_status = conn.execute(
            "SELECT status FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
    assert mutated_status == "conflict"
    resumed = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id=str(job_id),
            batch_size=1,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert resumed.published is True
    replay = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=True,
            check=False,
            apply=True,
            expected_digest=preview.proposal_digest,
            batch_size=1,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert replay.published is True
    del successor


def _archive_prechange(dest: Path) -> Path:
    dest.mkdir(parents=True, exist_ok=True)
    archive = dest / "c450fde.tar"
    subprocess.run(
        ["git", "archive", "--format=tar", "-o", str(archive), "c450fde"],
        check=True,
        cwd=Path(__file__).resolve().parents[2],
    )
    extracted = dest / "src-root"
    extracted.mkdir()
    with tarfile.open(archive) as tar:
        tar.extractall(extracted)
    return extracted / "src"


def _prechange_recalculate(
    src: Path, db_path: Path, artifact_root: Path, payload: dict[str, object]
):
    env = os.environ.copy()
    env["PYTHONPATH"] = str(src)
    script = """
import json, sys
from pathlib import Path
from ai_dev_loop.scheduler.application.usage_recalculate import (
    parse_usage_recalculate_request,
    run_usage_recalculate,
)
from ai_dev_loop.scheduler.application.usage_publication import UsageRecalculateBarrier
request = parse_usage_recalculate_request(**json.loads(sys.argv[1]))
kwargs = dict(db_path=Path(sys.argv[2]), artifact_root=Path(sys.argv[3]))
if len(sys.argv) > 4:
    kwargs["barrier"] = sys.argv[4]
try:
    receipt = run_usage_recalculate(request, **kwargs)
except UsageRecalculateBarrier as exc:
    print(json.dumps({"barrier": str(exc)}))
    raise SystemExit(0)
print(json.dumps({
    "proposal_digest": receipt.proposal_digest,
    "input_digest": getattr(receipt, "input_digest", None),
    "algorithm_version": receipt.algorithm_version,
    "published": getattr(receipt, "published", None),
}))
"""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            script,
            json.dumps(payload),
            str(db_path),
            str(artifact_root),
            *(["before_batch_commit"] if payload.get("apply") else []),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize("historical", [False, True])
def test_f20_prechange_v1_job_survives_upgrade(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    monkeypatch.setattr(
        codex_rollout,
        "capture",
        lambda *_args, **_kwargs: {"usage_rollout_error": "codex_rollout_unverified"},
    )
    monkeypatch.setattr(
        codex_usage,
        "capture",
        lambda *_args, **_kwargs: {"usage_rollout_error": "codex_rollout_unverified"},
    )
    monkeypatch.setattr(
        token_usage_capture,
        "capture",
        lambda *_args, **_kwargs: {"usage_rollout_error": "codex_rollout_unverified"},
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([usage(100)]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    executable = fake_clis["bin_dir"] / "codex"
    original = executable.read_text()
    needle = '{"type": "turn.completed", "usage": contribution, **({"usage_scope": "turn"} if os.environ.get("FAKE_CODEX_PER_TURN") else {})}'
    assert original.count(needle) >= 1
    executable.write_text(
        original.replace(
            needle,
            '{"type": "turn.completed", "turn_id": "stdout-b", "usage": contribution, **({"usage_scope": "turn"} if os.environ.get("FAKE_CODEX_PER_TURN") else {})}',
        ),
        encoding="utf-8",
    )
    executable.chmod(0o755)
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    _run_until(_tick(git_repo, scheduler_paths), run, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    src = _archive_prechange(tmp_path / "prechange")
    snapshot_db = tmp_path / "snapshot-engine.sqlite3"
    snapshot_artifacts = tmp_path / "snapshot-artifacts"
    shutil.copy2(scheduler_paths["db_path"], snapshot_db)
    shutil.copytree(scheduler_paths["artifact_root"], snapshot_artifacts)
    pre = _prechange_recalculate(
        src,
        scheduler_paths["db_path"],
        scheduler_paths["artifact_root"],
        {"all_runs": True, "check": True, "batch_size": 100, "max_attempts": 100000},
    )
    current = _preview(scheduler_paths, batch_size=100)
    assert current.algorithm_version == "history-recalculate-v1"
    assert current.proposal_digest == pre["proposal_digest"]
    assert current.input_digest == pre["input_digest"]
    interrupted = _prechange_recalculate(
        src,
        scheduler_paths["db_path"],
        scheduler_paths["artifact_root"],
        {
            "all_runs": True,
            "check": False,
            "apply": True,
            "expected_digest": pre["proposal_digest"],
            "batch_size": 1,
            "max_attempts": 100000,
        },
    )
    assert "barrier" in interrupted
    _checkpoint(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        stored = conn.execute(
            "SELECT proposal_digest, algorithm_version FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
    assert stored[0] == pre["proposal_digest"]
    assert stored[1] == "history-recalculate-v1"
    resumed = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id=str(job_id),
            batch_size=1,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert resumed.published is True
    replay = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=True,
            check=False,
            apply=True,
            expected_digest=pre["proposal_digest"],
            batch_size=1,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert replay.published is True

    mutated_db = tmp_path / "mutated-engine.sqlite3"
    mutated_artifacts = tmp_path / "mutated-artifacts"
    shutil.copy2(snapshot_db, mutated_db)
    shutil.copytree(snapshot_artifacts, mutated_artifacts)
    interrupted_mut = _prechange_recalculate(
        src,
        mutated_db,
        mutated_artifacts,
        {
            "all_runs": True,
            "check": False,
            "apply": True,
            "expected_digest": pre["proposal_digest"],
            "batch_size": 1,
            "max_attempts": 100000,
        },
    )
    assert "barrier" in interrupted_mut
    mutated_paths = {"db_path": mutated_db, "artifact_root": mutated_artifacts}
    mutated_preview = _preview(mutated_paths, batch_size=100)
    mutated_stdout = _authoritative_stdout(mutated_paths, mutated_preview)
    mutated_stdout.write_bytes(mutated_stdout.read_bytes() + b" ")
    _checkpoint(mutated_db)
    with sqlite3.connect(mutated_db) as conn:
        mutated_job = conn.execute(
            "SELECT job_id FROM scheduler_usage_recalculate_jobs"
        ).fetchone()[0]
    with pytest.raises(SchedulerEngineError):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                resume_job_id=str(mutated_job),
                batch_size=1,
                max_attempts=100000,
            ),
            db_path=mutated_db,
            artifact_root=mutated_artifacts,
        )
    with sqlite3.connect(mutated_db) as conn:
        mutated_status = conn.execute(
            "SELECT status FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
            (mutated_job,),
        ).fetchone()[0]
    assert mutated_status == "conflict"
    del run


def test_f21_historical_bootstrap_without_local_counters(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_BOOTSTRAP", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([usage(100)]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    _run_until(_tick(git_repo, scheduler_paths), run, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    _make_historical(scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    rows = [item for item in preview.attempts if item.role == "implementer"]
    assert rows
    assert rows[0].corrected.total_tokens == 100
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            run,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.recovery_lineage.known_total_tokens == 100


@pytest.mark.parametrize("historical", [False, True])
def test_f22_global_gap_preview_and_publication(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("GLOBAL_BEFORE_FAILURE", "1")
    monkeypatch.setenv("LAST_USAGE", "4")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: datetime.now(UTC))
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == source
    ]
    successor_amounts = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == successor
    ]
    assert 10 not in failed
    assert 4 in failed
    assert 70 in successor_amounts
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            successor,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.direct.known_total_tokens == 70
    del blocked


@pytest.mark.parametrize("role", ["IMPLEMENTER", "REVIEW"])
def test_f11_genuine_resume_malformed_rollout(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, role: str
) -> None:
    totals = [100, 140] if role == "IMPLEMENTER" else [33, 33]
    _with_rollouts(fake_clis, monkeypatch, tmp_path, role, totals)
    monkeypatch.setenv("TRUNCATED_TAIL", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "impl.txt")
    monkeypatch.setenv(
        "FAKE_CODEX_" + role + "_USAGE_SEQUENCE_JSON",
        json.dumps([usage(totals[0]), usage(totals[1])]),
    )
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_SEQUENCE",
        "success,success" if role == "IMPLEMENTER" else "success",
    )
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_SEQUENCE",
        "findings,no_findings" if role == "IMPLEMENTER" else "findings,no_findings",
    )
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    _run_until(_tick(git_repo, scheduler_paths), run, "completed", limit=200)
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    role_name = "implementer" if role == "IMPLEMENTER" else "reviewer"
    rows = [item for item in preview.attempts if item.role == role_name]
    diagnostics = {code for item in rows for code in item.diagnostics} | {
        code for item in rows for code in item.missing_evidence
    }
    assert "codex_rollout_corrupt" in diagnostics
    assert any(item.original.total_tokens in totals for item in rows)


def _implementer_rollout() -> Path:
    return next(path for path in _rollout_files() if IMPLEMENTER_ID in path.name)


def _write_rollout(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
    path.chmod(0o600)


@pytest.mark.parametrize("historical", [False, True])
def test_f19_disputed_turn_rollout_does_not_publish_215(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 145, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: datetime.now(UTC))
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    amounts = [value for value in _implementer_amounts(preview) if value is not None]
    assert 215 not in amounts
    assert sum(amounts) != 215
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        assert _lineage_total(scheduler_paths, successor) != 215
    del blocked, source


@pytest.mark.parametrize("historical", [False, True])
def test_f22_counterless_successor_after_global_gap(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    successor = (
        _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
        if historical
        else _build_selected_rollout_gap(
            git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
        )
    )
    target = _implementer_rollout()
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten = []
    inserted = False
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if (
            not inserted
            and payload.get("type") == "task_started"
            and payload.get("turn_id") == "turn-2"
        ):
            rewritten.append(
                {
                    "type": "event_msg",
                    "timestamp": record.get("timestamp"),
                    "payload": {"type": "token_count", "info": {"total_token_usage": usage(180)}},
                }
            )
            inserted = True
        if (
            payload.get("type") == "token_count"
            and payload.get("info", {}).get("total_token_usage", {}).get("total_tokens") == 210
        ):
            continue
        rewritten.append(record)
    _write_rollout(target, rewritten)
    preview = _preview_rollouts(scheduler_paths)
    successor_rows = [
        item for item in preview.attempts if item.run_id == successor and item.role == "implementer"
    ]
    assert successor_rows
    assert successor_rows[0].corrected.total_tokens != 70
    assert 70 not in _implementer_amounts(preview)


@pytest.mark.parametrize("historical", [False, True])
def test_f22_closed_endpoint_allows_later_subtraction(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("GLOBAL_BEFORE_FAILURE", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    successor_amounts = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == successor
    ]
    assert 70 in successor_amounts
    del blocked, source


@pytest.mark.parametrize("historical", [False, True])
def test_f22_two_local_increments_keep_fourteen(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 150, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("GLOBAL_BEFORE_FAILURE", "1")
    monkeypatch.setenv(
        "FAILURE_LOCAL_STEPS",
        json.dumps(
            [
                {"total": usage(140), "last": usage(4)},
                {"total": usage(150), "last": usage(10)},
            ]
        ),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == source
    ]
    assert 14 in failed
    del blocked, successor


@pytest.mark.parametrize("historical", [False, True])
def test_f03_local_proof_survives_foreign_span(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    successor = (
        _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
        if historical
        else _build_selected_rollout_gap(
            git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
        )
    )
    target = _implementer_rollout()
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten = []
    inserted = False
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        info = payload.get("info") if isinstance(payload.get("info"), dict) else None
        if (
            not inserted
            and payload.get("type") == "task_started"
            and payload.get("turn_id") == "turn-1"
        ):
            rewritten.extend(
                [
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_started", "turn_id": "foreign"},
                    },
                    {
                        "type": "turn_context",
                        "timestamp": record.get("timestamp"),
                        "payload": {"model": "other", "turn_id": "foreign"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {
                            "type": "token_count",
                            "info": {"total_token_usage": usage(130)},
                        },
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_complete", "turn_id": "foreign"},
                    },
                ]
            )
            inserted = True
        if isinstance(info, dict) and info.get("total_token_usage", {}).get("total_tokens") == 140:
            info["last_token_usage"] = usage(10)
        rewritten.append(record)
    _write_rollout(target, rewritten)
    preview = _preview_rollouts(scheduler_paths)
    amounts = _implementer_amounts(preview)
    assert 10 in amounts
    assert 70 in amounts
    assert 100 in amounts
    del successor


@pytest.mark.parametrize("historical", [False, True])
def test_f21_foreign_before_counterless_bootstrap(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_BOOTSTRAP", "1")
    monkeypatch.setenv("FOREIGN_BEFORE_BOOTSTRAP", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([usage(100)]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=None if historical else (lambda: datetime.now(UTC)),
    )
    _run_until(tick, run, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    rows = [item for item in preview.attempts if item.role == "implementer"]
    assert rows
    assert rows[0].corrected.total_tokens != 100


@pytest.mark.parametrize("historical", [False, True])
def test_f23_discontinuity_and_mixed_scope_block_recovery(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    successor = (
        _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
        if historical
        else _build_selected_rollout_gap(
            git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
        )
    )
    target_row = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], successor)
        if str(row["component"]) == "codex_implementer"
    )

    def decrease(text: str) -> str:
        extra = [
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 150, "output_tokens": 0, "total_tokens": 150},
                }
            ),
            json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"input_tokens": 100, "output_tokens": 0, "total_tokens": 100},
                }
            ),
        ]
        return text.rstrip() + "\n" + "\n".join(extra) + "\n"

    _rewrite_events(scheduler_paths, target_row, decrease)
    if not historical:
        _downgrade_to_schema_22(scheduler_paths["db_path"])
        with sqlite3.connect(scheduler_paths["db_path"]) as conn:
            conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'codex'")
            conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'codex'")
            conn.commit()
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed_rows = [
        item for item in preview.attempts if item.attempt_id == str(target_row["attempt_id"])
    ]
    assert failed_rows
    assert failed_rows[0].corrected.total_tokens != 100
    assert "codex_counter_discontinuity" in failed_rows[0].diagnostics or (
        "codex_counter_discontinuity" in failed_rows[0].missing_evidence
    )

    _downgrade_to_schema_22(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute("DELETE FROM scheduler_usage_observations WHERE provider = 'codex'")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts WHERE provider = 'codex'")
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    bootstrap = next(
        row
        for row in _attempt_rows(scheduler_paths["db_path"], successor)
        if str(row["component"]) == "codex_implementer"
    )

    def mixed(payload: dict[str, object]) -> None:
        payload["usage_counter_scope"] = "mixed"

    _rewrite_stdout(scheduler_paths, bootstrap, mixed)
    mixed_preview = _preview_rollouts(scheduler_paths)
    mixed_row = next(
        item for item in mixed_preview.attempts if item.attempt_id == str(bootstrap["attempt_id"])
    )
    assert mixed_row.corrected.total_tokens is None
    assert "codex_scope_unverified" in mixed_row.diagnostics


@pytest.mark.parametrize("historical", [False, True])
def test_f24_duplicate_turn_blocks_recovery(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    successor = (
        _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
        if historical
        else _build_selected_rollout_gap(
            git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
        )
    )
    target = _implementer_rollout()
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten = []
    inserted = False
    for record in records:
        rewritten.append(record)
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if (
            not inserted
            and payload.get("type") == "task_complete"
            and payload.get("turn_id") == "turn-1"
        ):
            rewritten.extend(
                [
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_started", "turn_id": "turn-1"},
                    },
                    {
                        "type": "turn_context",
                        "timestamp": record.get("timestamp"),
                        "payload": {"model": "gpt-5.5", "turn_id": "turn-1"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {
                            "type": "token_count",
                            "info": {"total_token_usage": usage(170)},
                        },
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_complete", "turn_id": "turn-1"},
                    },
                ]
            )
            inserted = True
    _write_rollout(target, rewritten)
    preview = _preview_rollouts(scheduler_paths)
    recovered = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.recovered and item.recovered.total_tokens
    ]
    assert 40 not in recovered
    assert "codex_rollout_ambiguous" in _diagnostics(preview)
    del successor


def test_f25_rehearsal_binds_private_codex_home(tmp_path: Path, monkeypatch) -> None:
    decoy = tmp_path / "operator-codex"
    rehearsal = tmp_path / "rehearsal"
    decoy_sessions = decoy / "sessions"
    synth = rehearsal / "codex"
    synth_sessions = synth / "sessions"
    for folder in (decoy, decoy_sessions, rehearsal, synth, synth_sessions):
        folder.mkdir(parents=True, exist_ok=True)
        folder.chmod(0o700)
    decoy_file = decoy_sessions / f"rollout-synthetic-{IMPLEMENTER_ID}.jsonl"
    decoy_file.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": IMPLEMENTER_ID}}) + "\n",
        encoding="utf-8",
    )
    decoy_file.chmod(0o600)
    opened: list[str] = []
    original = codex_rollout._rollout_fd

    def spy(stack, sid, deadline):
        opened.append(str(Path(os.environ["CODEX_HOME"])))
        return original(stack, sid, deadline)

    monkeypatch.setattr(codex_rollout, "_rollout_fd", spy)
    monkeypatch.setenv("HOME", str(rehearsal / "home"))
    monkeypatch.setenv("CODEX_HOME", str(decoy))
    frozen = codex_rollout.freeze_authenticated_rollout(IMPLEMENTER_ID)
    assert opened
    assert set(opened) == {str(decoy)}
    opened.clear()
    monkeypatch.setenv("CODEX_HOME", str(synth))
    assert Path(os.environ["CODEX_HOME"]).resolve().is_relative_to(rehearsal.resolve())
    missing = codex_rollout.freeze_authenticated_rollout(IMPLEMENTER_ID)
    assert opened
    assert set(opened) == {str(synth)}
    assert missing.diagnostic == "codex_rollout_missing"
    assert decoy_file.read_text(encoding="utf-8")
    del frozen
    del tmp_path


@pytest.mark.parametrize("historical", [False, True])
def test_f03_successor_local_span_excludes_foreign(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    successor = (
        _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
        if historical
        else _build_selected_rollout_gap(
            git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
        )
    )
    target = _implementer_rollout()
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten = []
    inserted_foreign = False
    inserted_local = False
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        info = payload.get("info") if isinstance(payload.get("info"), dict) else None
        if (
            not inserted_foreign
            and payload.get("type") == "task_started"
            and payload.get("turn_id") == "turn-2"
        ):
            rewritten.extend(
                [
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_started", "turn_id": "foreign"},
                    },
                    {
                        "type": "turn_context",
                        "timestamp": record.get("timestamp"),
                        "payload": {"model": "other", "turn_id": "foreign"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {
                            "type": "token_count",
                            "info": {"total_token_usage": usage(180)},
                        },
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_complete", "turn_id": "foreign"},
                    },
                ]
            )
            inserted_foreign = True
        if (
            not inserted_local
            and isinstance(info, dict)
            and info.get("total_token_usage", {}).get("total_tokens") == 210
        ):
            rewritten.append(
                {
                    "type": "event_msg",
                    "timestamp": record.get("timestamp"),
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": usage(190),
                            "last_token_usage": usage(10),
                        },
                    },
                }
            )
            info["last_token_usage"] = usage(20)
            inserted_local = True
        rewritten.append(record)
    _write_rollout(target, rewritten)
    preview = _preview_rollouts(scheduler_paths)
    successor_amounts = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == successor
    ]
    assert 20 in successor_amounts
    del successor_amounts


@pytest.mark.parametrize("historical", [False, True])
def test_f21_trailing_activity_blocks_counterless_bootstrap(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_BOOTSTRAP", "1")
    monkeypatch.setenv("AFTER_BOOTSTRAP_CLOSE", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([usage(100)]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=None if historical else (lambda: datetime.now(UTC)),
    )
    _run_until(tick, run, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    rows = [item for item in preview.attempts if item.role == "implementer"]
    assert rows
    assert rows[0].corrected.total_tokens != 100
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            run,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.direct.known_total_tokens != 100


def _strip_last_usage(records: list[dict[str, object]], total: int) -> None:
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        info = payload.get("info") if isinstance(payload.get("info"), dict) else None
        if (
            isinstance(info, dict)
            and info.get("total_token_usage", {}).get("total_tokens") == total
        ):
            info.pop("last_token_usage", None)


def _insert_counterless_foreign(
    records: list[dict[str, object]], *, before_turn: str
) -> list[dict[str, object]]:
    rewritten: list[dict[str, object]] = []
    inserted = False
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if (
            not inserted
            and payload.get("type") == "task_started"
            and payload.get("turn_id") == before_turn
        ):
            rewritten.extend(
                [
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_started", "turn_id": "foreign"},
                    },
                    {
                        "type": "turn_context",
                        "timestamp": record.get("timestamp"),
                        "payload": {"model": "other", "turn_id": "foreign"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_complete", "turn_id": "foreign"},
                    },
                ]
            )
            inserted = True
        rewritten.append(record)
    return rewritten


@pytest.mark.parametrize("historical", [False, True])
def test_f03_counterless_foreign_excludes_unproven_failure(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    successor = (
        _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
        if historical
        else _build_selected_rollout_gap(
            git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
        )
    )
    target = _implementer_rollout()
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten = _insert_counterless_foreign(records, before_turn="turn-1")
    _strip_last_usage(rewritten, 140)
    _write_rollout(target, rewritten)
    preview = _preview_rollouts(scheduler_paths)
    amounts = [value for value in _implementer_amounts(preview) if value is not None]
    assert 40 not in amounts
    assert 100 in amounts
    assert 70 in amounts
    assert sum(amounts) == 170
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        assert _lineage_total(scheduler_paths, successor) == 170
        report = scheduler_usage(
            successor,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.direct.known_total_tokens == 70


@pytest.mark.parametrize("historical", [False, True])
def test_f03_counterless_foreign_before_single_successor_measurement(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    successor = (
        _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
        if historical
        else _build_selected_rollout_gap(
            git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
        )
    )
    target = _implementer_rollout()
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten = _insert_counterless_foreign(records, before_turn="turn-2")
    _strip_last_usage(rewritten, 210)
    _write_rollout(target, rewritten)
    preview = _preview_rollouts(scheduler_paths)
    successor_amounts = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == successor
    ]
    assert 70 not in successor_amounts
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            successor,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.direct.known_total_tokens != 70


@pytest.mark.parametrize("historical", [False, True])
def test_f19_multi_measurement_turn_recovers_forty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv(
        "FAILURE_LOCAL_STEPS",
        json.dumps(
            [
                {"total": usage(120), "last": usage(20)},
                {"total": usage(140), "last": usage(20)},
            ]
        ),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    amounts = [value for value in _implementer_amounts(preview) if value is not None]
    assert 40 in amounts
    assert 100 in amounts
    assert 70 in amounts
    assert sum(amounts) == 210
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        assert _lineage_total(scheduler_paths, successor) == 210
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f19_multi_measurement_without_last_uses_baseline(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv(
        "FAILURE_LOCAL_STEPS",
        json.dumps(
            [
                {"total": usage(120)},
                {"total": usage(140)},
            ]
        ),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    amounts = [value for value in _implementer_amounts(preview) if value is not None]
    assert 40 in amounts
    assert sum(amounts) == 210
    del blocked, successor


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("with_last", [False, True])
def test_f22_global_gap_keeps_later_local_ten(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool, with_last: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 150, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("GLOBAL_BEFORE_FAILURE", "1")
    steps = [{"total": usage(140)}, {"total": usage(150)}]
    if with_last:
        steps[1]["last"] = usage(10)
    monkeypatch.setenv("FAILURE_LOCAL_STEPS", json.dumps(steps))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == source
    ]
    successor_amounts = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == successor
    ]
    assert 10 in failed
    assert 20 not in failed
    assert 60 in successor_amounts
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        assert _lineage_total(scheduler_paths, successor) == 170
    del blocked


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("after_close", [False, True])
@pytest.mark.parametrize("with_last", [False, True])
def test_f21_positive_global_activity_blocks_counterless_bootstrap(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    after_close: bool,
    with_last: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_BOOTSTRAP", "1")
    if after_close:
        monkeypatch.setenv("AFTER_BOOTSTRAP_CLOSE", "1")
        if with_last:
            monkeypatch.setenv("AFTER_BOOTSTRAP_LAST", "1")
    else:
        monkeypatch.setenv("GLOBAL_BEFORE_BOOTSTRAP", "1")
        if with_last:
            monkeypatch.setenv("GLOBAL_BEFORE_BOOTSTRAP_LAST", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([usage(100)]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=None if historical else (lambda: datetime.now(UTC)),
    )
    _run_until(tick, run, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    rows = [item for item in preview.attempts if item.role == "implementer"]
    assert rows
    assert rows[0].corrected.total_tokens != 100
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            run,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.direct.known_total_tokens != 100


def test_f23_selected_invalid_counters_block_rollout_publication(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "fail_after_usage,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([[usage(150), usage(100)], usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: datetime.now(UTC))
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        facts = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_attempt_facts WHERE provider = 'codex'"
        ).fetchone()[0]
        selections = conn.execute("SELECT COUNT(*) FROM scheduler_codex_usage_active").fetchone()
    assert facts
    unflagged = _preview(scheduler_paths, batch_size=100)
    failed = [
        item for item in unflagged.attempts if item.run_id == source and item.role == "implementer"
    ]
    assert failed
    assert failed[0].corrected.total_tokens is None
    preview = _preview_rollouts(scheduler_paths)
    recovered = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == source
    ]
    assert 100 not in recovered
    assert any(
        "codex_invalid_counters" in item.diagnostics
        or "codex_invalid_counters" in item.missing_evidence
        for item in preview.attempts
        if item.run_id == source and item.role == "implementer"
    )
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            source,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.direct.known_total_tokens != 100
        successor_report = scheduler_usage(
            successor,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert successor_report.direct.known_total_tokens != 110
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM scheduler_usage_attempt_facts WHERE provider = 'codex'"
            ).fetchone()[0]
            == facts
        )
        assert (
            conn.execute("SELECT COUNT(*) FROM scheduler_codex_usage_active").fetchone()
            == selections
        )
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f17_rewriting_later_failure_keeps_first_forty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=lambda: datetime.now(UTC),
    )
    _drive_until_blocked(tick, source)
    second = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _drive_until_blocked(tick, second)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(second, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=200)
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    intact = _preview_rollouts(scheduler_paths)
    assert 100 in _implementer_amounts(intact)
    assert 40 in _implementer_amounts(intact)
    target = _implementer_rollout()
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        info = payload.get("info") if isinstance(payload.get("info"), dict) else None
        if isinstance(info, dict) and info.get("total_token_usage", {}).get("total_tokens") == 180:
            info["total_token_usage"] = usage(185)
    _write_rollout(target, records)
    preview = _preview_rollouts(scheduler_paths)
    amounts = _implementer_amounts(preview)
    assert 100 in amounts
    assert 40 in amounts
    failed_second = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == second
    ]
    successor_amounts = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == successor
    ]
    assert 40 not in failed_second
    assert 45 not in failed_second
    assert 30 not in successor_amounts
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            source,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.recovery_lineage.known_total_tokens is None or 40 in {
            report.direct.known_total_tokens,
            report.recovery_lineage.known_total_tokens,
        }


@pytest.mark.parametrize("historical", [False, True])
def test_f24_duplicate_turn_keeps_later_independent_twenty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    successor = (
        _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
        if historical
        else _build_selected_rollout_gap(
            git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
        )
    )
    target = _implementer_rollout()
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten = []
    inserted = False
    for record in records:
        rewritten.append(record)
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if (
            not inserted
            and payload.get("type") == "task_complete"
            and payload.get("turn_id") == "turn-1"
        ):
            rewritten.extend(
                [
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_started", "turn_id": "turn-1"},
                    },
                    {
                        "type": "turn_context",
                        "timestamp": record.get("timestamp"),
                        "payload": {"model": "gpt-5.5", "turn_id": "turn-1"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {
                            "type": "token_count",
                            "info": {"total_token_usage": usage(170)},
                        },
                    },
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {"type": "task_complete", "turn_id": "turn-1"},
                    },
                ]
            )
            inserted = True
    successor_records = []
    inserted_local = False
    for record in rewritten:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        info = payload.get("info") if isinstance(payload.get("info"), dict) else None
        if (
            not inserted_local
            and isinstance(info, dict)
            and info.get("total_token_usage", {}).get("total_tokens") == 210
        ):
            successor_records.append(
                {
                    "type": "event_msg",
                    "timestamp": record.get("timestamp"),
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": usage(190),
                            "last_token_usage": usage(20),
                        },
                    },
                }
            )
            info["last_token_usage"] = usage(20)
            inserted_local = True
        successor_records.append(record)
    _write_rollout(target, successor_records)
    preview = _preview_rollouts(scheduler_paths)
    recovered = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.recovered and item.recovered.total_tokens
    ]
    successor_amounts = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == successor
    ]
    assert 40 not in recovered
    assert 20 in successor_amounts
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        assert _lineage_total(scheduler_paths, successor) == 120


def test_f25_unflagged_and_rollout_alternatives_are_independent(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_rollout_gap(
        git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
    )
    first = tmp_path / "copy-v1"
    second = tmp_path / "copy-rollouts"
    for dest in (first, second):
        dest.mkdir()
        shutil.copy2(scheduler_paths["db_path"], dest / "engine.sqlite3")
        shutil.copytree(scheduler_paths["artifact_root"], dest / "artifacts")
    v1_paths = {"db_path": first / "engine.sqlite3", "artifact_root": first / "artifacts"}
    rollout_paths = {"db_path": second / "engine.sqlite3", "artifact_root": second / "artifacts"}
    v1 = _preview(v1_paths, batch_size=100)
    rollouts = _preview_rollouts(rollout_paths)
    assert v1.algorithm_version == "history-recalculate-v1"
    assert rollouts.algorithm_version == "history-recalculate-codex-rollouts-v1"
    applied_v1 = _apply(v1_paths, v1.proposal_digest)
    applied_rollouts = _apply_rollouts(rollout_paths, rollouts.proposal_digest)
    assert applied_v1.published is True
    assert applied_rollouts.published is True
    stale = _preview_rollouts(v1_paths)
    assert stale.proposal_digest != rollouts.proposal_digest
    del successor
    docs = Path("docs/operacion/respaldo-estadisticas-sqlite.md").read_text(encoding="utf-8")
    assert "Alternativa A" in docs
    assert "Alternativa B" in docs
    assert "preview nuevo" in docs or "digest fresco" in docs


def _cache_usage(total: int, cached: int) -> dict[str, int]:
    return {
        "input_tokens": total,
        "output_tokens": 0,
        "total_tokens": total,
        "cached_input_tokens": cached,
    }


@pytest.mark.parametrize("historical", [False, True])
def test_f03_unmeasured_foreign_before_counted_bootstrap_excludes_hundred(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("UNMEASURED_FOREIGN_BEFORE_BOOTSTRAP", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([usage(100)]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=None if historical else (lambda: datetime.now(UTC)),
    )
    _run_until(tick, run, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    rows = [item for item in preview.attempts if item.role == "implementer"]
    assert rows
    assert rows[0].corrected.total_tokens != 100
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        report = scheduler_usage(
            run,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        assert report.direct.known_total_tokens != 100


@pytest.mark.parametrize("historical", [False, True])
def test_f03_counterless_foreign_local_twenty_publishes_190(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("COUNTERLESS_FOREIGN_BEFORE", "1")
    monkeypatch.setenv(
        "FAILURE_LOCAL_STEPS",
        json.dumps([{"total": usage(120)}, {"total": usage(140)}]),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        target = _implementer_rollout()
        records = [
            json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line
        ]
        rewritten = _insert_counterless_foreign(records, before_turn="turn-1")
        _write_rollout(target, rewritten)
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    amounts = [value for value in _implementer_amounts(preview) if value is not None]
    assert 40 not in amounts
    assert 20 in amounts
    assert 70 in amounts
    failed = [
        item for item in preview.attempts if item.role == "implementer" and item.run_id == source
    ]
    assert any(
        item.corrected.total_tokens == 20 and item.classification == "partial" for item in failed
    )
    applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
    assert applied.published is True
    assert _lineage_total(scheduler_paths, successor) == 190
    correction = [
        item
        for item in scheduler_usage(
            source,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        ).direct.breakdowns
        if item.role == "implementer" and item.stage == "correction"
    ]
    assert correction
    assert correction[0].coverage == "partial"
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f19_mixed_last_usage_publishes_210(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv(
        "FAILURE_LOCAL_STEPS",
        json.dumps([{"total": usage(120)}, {"total": usage(140), "last": usage(20)}]),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    amounts = [value for value in _implementer_amounts(preview) if value is not None]
    assert 40 in amounts
    assert sum(amounts) == 210
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        assert _lineage_total(scheduler_paths, successor) == 210
    del blocked


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("counterless_successor", [True, False])
def test_f22_trailing_global_keeps_failure_forty(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    counterless_successor: bool,
) -> None:
    if historical:
        successor = _build_historical_rollout_gap(
            git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
        )
        target = _implementer_rollout()
        records = [
            json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line
        ]
        rewritten = []
        inserted = False
        for record in records:
            payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
            if (
                not inserted
                and payload.get("type") == "task_started"
                and payload.get("turn_id") == "turn-2"
            ):
                rewritten.append(
                    {
                        "type": "event_msg",
                        "timestamp": record.get("timestamp"),
                        "payload": {
                            "type": "token_count",
                            "info": {"total_token_usage": usage(180)},
                        },
                    }
                )
                inserted = True
            if (
                counterless_successor
                and payload.get("type") == "token_count"
                and payload.get("info", {}).get("total_token_usage", {}).get("total_tokens") == 210
            ):
                continue
            if (
                not counterless_successor
                and payload.get("type") == "token_count"
                and payload.get("info", {}).get("total_token_usage", {}).get("total_tokens") == 210
            ):
                payload.get("info", {}).pop("last_token_usage", None)
            rewritten.append(record)
        _strip_last_usage(rewritten, 140)
        _write_rollout(target, rewritten)
    else:
        _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
        monkeypatch.setenv("EXPLICIT_TURN", "1")
        monkeypatch.setenv("AFTER_CLOSE", json.dumps({"total_token_usage": usage(180)}))
        monkeypatch.setenv(
            "FAILURE_LOCAL_STEPS",
            json.dumps([{"total": usage(140)}]),
        )
        if counterless_successor:
            monkeypatch.setenv("NO_SUCCESSOR_COUNTERS", "1")
        monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
        monkeypatch.setenv(
            "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
            json.dumps([usage(100), None, usage(210)]),
        )
        monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
        source = _submit(git_repo, scheduler_paths)
        start_run(source, db_path=scheduler_paths["db_path"])
        tick = _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC))
        blocked = _drive_until_blocked(tick, source)
        successor = (
            ImplementerRetryService(
                tick.store, tick.artifacts, now_factory=lambda: datetime.now(UTC)
            )
            .retry(source, force=True)
            .run_id
        )
        _run_until(tick, successor, "completed", limit=160)
        _checkpoint(scheduler_paths["db_path"])
        del blocked
    preview = _preview_rollouts(scheduler_paths)
    amounts = [value for value in _implementer_amounts(preview) if value is not None]
    assert 40 in amounts
    assert 70 not in amounts
    assert 30 not in amounts
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        assert _lineage_total(scheduler_paths, successor) == 140


@pytest.mark.parametrize("historical", [False, True])
def test_f21_clean_counterless_bootstrap_recovers_chain(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_BOOTSTRAP", "1")
    monkeypatch.setenv("LAST_USAGE", "40")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    target = _implementer_rollout()
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        info = payload.get("info") if isinstance(payload.get("info"), dict) else None
        total = None
        if isinstance(info, dict) and isinstance(info.get("total_token_usage"), dict):
            total = info["total_token_usage"].get("total_tokens")
        if total == 140:
            info["last_token_usage"] = usage(40)
        elif total == 210:
            info["last_token_usage"] = usage(70)
    _write_rollout(target, records)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    amounts = [value for value in _implementer_amounts(preview) if value is not None]
    assert 100 in amounts
    assert 40 in amounts
    assert 70 in amounts
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        assert _lineage_total(scheduler_paths, successor) == 210
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f24_duplicate_foreign_ids_publish_170(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    successor = (
        _build_historical_rollout_gap(git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path)
        if historical
        else _build_selected_rollout_gap(
            git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
        )
    )
    target = _implementer_rollout()
    records = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line]
    rewritten = []
    inserted = False
    for record in records:
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        if (
            not inserted
            and payload.get("type") == "task_started"
            and payload.get("turn_id") == "turn-1"
        ):
            stamp = record.get("timestamp")
            rewritten.extend(
                [
                    {
                        "type": "event_msg",
                        "timestamp": stamp,
                        "payload": {"type": "task_started", "turn_id": "foreign"},
                    },
                    {
                        "type": "turn_context",
                        "timestamp": stamp,
                        "payload": {"model": "other", "turn_id": "foreign"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": stamp,
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": usage(130),
                                "last_token_usage": usage(30),
                            },
                        },
                    },
                    {
                        "type": "event_msg",
                        "timestamp": stamp,
                        "payload": {"type": "task_complete", "turn_id": "foreign"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": stamp,
                        "payload": {"type": "task_started", "turn_id": "foreign"},
                    },
                    {
                        "type": "turn_context",
                        "timestamp": stamp,
                        "payload": {"model": "other", "turn_id": "foreign"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": stamp,
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "total_token_usage": usage(135),
                                "last_token_usage": usage(5),
                            },
                        },
                    },
                    {
                        "type": "event_msg",
                        "timestamp": stamp,
                        "payload": {"type": "task_complete", "turn_id": "foreign"},
                    },
                ]
            )
            inserted = True
        rewritten.append(record)
    _strip_last_usage(rewritten, 140)
    _write_rollout(target, rewritten)
    preview = _preview_rollouts(scheduler_paths)
    amounts = [value for value in _implementer_amounts(preview) if value is not None]
    assert 10 not in amounts
    assert 40 not in amounts
    assert 70 in amounts
    if preview.fit_to_publish:
        applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
        assert applied.published is True
        assert _lineage_total(scheduler_paths, successor) == 170


@pytest.mark.parametrize("omit_stdout_cache", [False, True])
def test_f07_turn_cache_preview_publication_and_restore(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, omit_stdout_cache: bool
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv(
        "LOCAL_COUNTERS",
        json.dumps([_cache_usage(100, 10)]),
    )
    stdout = usage(100) if omit_stdout_cache else _cache_usage(100, 20)
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([stdout]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "no_findings")
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    _run_until(
        _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC)),
        run,
        "completed",
        limit=160,
    )
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    rows = [item for item in preview.attempts if item.role == "implementer"]
    assert rows
    if omit_stdout_cache:
        assert rows[0].corrected.cache_read == 10
        if preview.fit_to_publish:
            applied = _apply_rollouts(scheduler_paths, preview.proposal_digest)
            assert applied.published is True
            backup = tmp_path / "restore-cache"
            backup.mkdir()
            with sqlite3.connect(scheduler_paths["db_path"]) as source:
                source.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                target = sqlite3.connect(backup / "engine.sqlite3")
                try:
                    source.backup(target)
                finally:
                    target.close()
            monkeypatch.setenv("CODEX_HOME", str(tmp_path / "hidden-codex"))
            restored = scheduler_usage(
                run,
                db_path=backup / "engine.sqlite3",
                artifact_root=tmp_path / "missing-artifacts",
            )
            caches = [
                category.known_total
                for breakdown in restored.direct.breakdowns
                for category in [breakdown.categories.get("cache_read")]
                if category is not None
            ]
            assert 10 in caches
    else:
        assert rows[0].corrected.cache_read != 20
        assert (
            "codex_rollout_conflict" in rows[0].diagnostics or rows[0].classification == "conflict"
        )


def test_f20_unflagged_fail_after_usage_keeps_v1_digests(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "fail_after_usage")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([[usage(150), usage(100)]]),
    )
    run = _submit(git_repo, scheduler_paths)
    start_run(run, db_path=scheduler_paths["db_path"])
    _drive_until_blocked(
        _tick(git_repo, scheduler_paths, now_factory=lambda: datetime.now(UTC)),
        run,
    )
    _checkpoint(scheduler_paths["db_path"])
    src = _archive_prechange(tmp_path / "prechange-invalid")
    snapshot_db = tmp_path / "snapshot-engine.sqlite3"
    snapshot_artifacts = tmp_path / "snapshot-artifacts"
    shutil.copy2(scheduler_paths["db_path"], snapshot_db)
    shutil.copytree(scheduler_paths["artifact_root"], snapshot_artifacts)
    pre = _prechange_recalculate(
        src,
        scheduler_paths["db_path"],
        scheduler_paths["artifact_root"],
        {"all_runs": True, "check": True, "batch_size": 100, "max_attempts": 100000},
    )
    current = _preview(scheduler_paths, batch_size=100)
    assert current.algorithm_version == "history-recalculate-v1"
    assert current.proposal_digest == pre["proposal_digest"]
    assert current.input_digest == pre["input_digest"]
    interrupted = _prechange_recalculate(
        src,
        scheduler_paths["db_path"],
        scheduler_paths["artifact_root"],
        {
            "all_runs": True,
            "check": False,
            "apply": True,
            "expected_digest": pre["proposal_digest"],
            "batch_size": 1,
            "max_attempts": 100000,
        },
    )
    assert "barrier" in interrupted
    _checkpoint(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
    resumed = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id=str(job_id),
            batch_size=1,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert resumed.published is True
    replay = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=True,
            check=False,
            apply=True,
            expected_digest=pre["proposal_digest"],
            batch_size=1,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert replay.published is True
    mutated_db = tmp_path / "mutated-engine.sqlite3"
    mutated_artifacts = tmp_path / "mutated-artifacts"
    shutil.copy2(snapshot_db, mutated_db)
    shutil.copytree(snapshot_artifacts, mutated_artifacts)
    interrupted_mut = _prechange_recalculate(
        src,
        mutated_db,
        mutated_artifacts,
        {
            "all_runs": True,
            "check": False,
            "apply": True,
            "expected_digest": pre["proposal_digest"],
            "batch_size": 1,
            "max_attempts": 100000,
        },
    )
    assert "barrier" in interrupted_mut
    mutated_paths = {"db_path": mutated_db, "artifact_root": mutated_artifacts}
    mutated_preview = _preview(mutated_paths, batch_size=100)
    mutated_stdout = _authoritative_stdout(mutated_paths, mutated_preview)
    mutated_stdout.write_bytes(mutated_stdout.read_bytes() + b" ")
    _checkpoint(mutated_db)
    with sqlite3.connect(mutated_db) as conn:
        mutated_job = conn.execute(
            "SELECT job_id FROM scheduler_usage_recalculate_jobs"
        ).fetchone()[0]
    with pytest.raises(SchedulerEngineError):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                resume_job_id=str(mutated_job),
                batch_size=1,
                max_attempts=100000,
            ),
            db_path=mutated_db,
            artifact_root=mutated_artifacts,
        )
    with sqlite3.connect(mutated_db) as conn:
        mutated_status = conn.execute(
            "SELECT status FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
            (mutated_job,),
        ).fetchone()[0]
    assert mutated_status == "conflict"
    flagged = _preview_rollouts(scheduler_paths)
    assert any(
        "codex_invalid_counters" in item.diagnostics
        or "codex_invalid_counters" in item.missing_evidence
        for item in flagged.attempts
        if item.run_id == run and item.role == "implementer"
    )


def _implementer_rows(preview, run_id: str):
    rows = [
        item
        for item in preview.attempts
        if item.provider == "codex" and item.role == "implementer" and item.run_id == run_id
    ]
    assert rows
    return rows


def _run_implementer_amount(preview, run_id: str) -> int | None:
    known = [
        item.corrected.total_tokens
        for item in _implementer_rows(preview, run_id)
        if item.corrected.total_tokens is not None
    ]
    return known[0] if known else None


def _publish_rollouts(paths: dict[str, Path], preview) -> None:
    applied = _apply_rollouts(paths, preview.proposal_digest)
    assert applied.published is True


def _drive_forced_successors(tick, source: str, clock, count: int) -> list[str]:
    runs = [source]
    current = source
    for _ in range(count):
        blocked = _drive_until_blocked(tick, current)
        assert blocked.block_reason_kind == "codex_implementer_failure"
        current = (
            ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
            .retry(current, force=True)
            .run_id
        )
        runs.append(current)
    _run_until(tick, current, "completed", limit=200)
    return runs


@pytest.mark.parametrize("historical", [False, True])
def test_f03_counterless_predecessor_does_not_double_credit_forty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail_after_usage,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), usage(40), None, usage(30)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    source_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[0])]
    first_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[1])]
    second_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[2])]
    assert 100 in source_amounts
    assert 40 in source_amounts
    assert first_amounts == [40]
    assert 80 not in first_amounts
    assert second_amounts == [30]
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == 210
    report = scheduler_usage(
        runs[-1],
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert report.recovery_lineage.known_total_tokens == 210


@pytest.mark.parametrize("historical", [False, True])
def test_f03_second_counterless_failure_cannot_claim_eighty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, None, usage(30)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    source_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[0])]
    first_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[1])]
    second_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[2])]
    assert 100 in source_amounts
    assert None in source_amounts
    assert 80 not in first_amounts
    assert first_amounts[0] in {None, 40}
    assert second_amounts == [30]
    _publish_rollouts(scheduler_paths, preview)
    lineage = _lineage_total(scheduler_paths, runs[-1])
    assert lineage != 250
    assert lineage != 180


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("with_last", [True, False])
def test_f19_single_measurement_keeps_whole_task_forty(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    with_last: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    step: dict[str, object] = {"total": usage(140)}
    if with_last:
        step["last"] = usage(10)
    monkeypatch.setenv("FAILURE_LOCAL_STEPS", json.dumps([step]))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.run_id == source
    ]
    assert 100 in failed
    assert 40 in failed
    assert 10 not in failed
    assert _run_implementer_amount(preview, successor) == 70
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 210
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f21_counterless_session_predecessor_keeps_successor_seventy(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail_after_usage,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), usage(140), usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    unflagged = _preview(scheduler_paths)
    unflagged_amounts = [
        item.corrected.total_tokens
        for item in unflagged.attempts
        if item.role == "implementer" and item.corrected.total_tokens is not None
    ]
    assert 100 in unflagged_amounts
    assert 40 in unflagged_amounts
    assert 70 in unflagged_amounts
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    amounts = [
        item.corrected.total_tokens
        for item in preview.attempts
        if item.role == "implementer" and item.corrected.total_tokens is not None
    ]
    assert 70 in amounts
    assert 100 in amounts
    assert 40 in amounts
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 210
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f21_zero_quota_before_counterless_bootstrap_keeps_chain(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_BOOTSTRAP", "1")
    monkeypatch.setenv("ZERO_QUOTA", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    amounts = [value for value in _implementer_amounts(preview) if value is not None]
    assert 100 in amounts
    assert 40 in amounts
    assert 70 in amounts
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 210
    del blocked


def _sqlite_implementer_correction(paths: dict[str, Path], run_id: str):
    report = scheduler_usage(run_id, db_path=paths["db_path"], artifact_root=paths["artifact_root"])
    rows = [
        item
        for item in report.direct.breakdowns
        if item.role == "implementer" and item.stage == "correction"
    ]
    assert rows
    return rows[0]


@pytest.mark.parametrize("historical", [False, True])
def test_f27_counterless_foreign_local_twenty_stays_partial(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("COUNTERLESS_FOREIGN_BEFORE", "1")
    monkeypatch.setenv(
        "FAILURE_LOCAL_STEPS",
        json.dumps([{"total": usage(120)}, {"total": usage(140)}]),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        target = _implementer_rollout()
        records = [
            json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line
        ]
        rewritten = _insert_counterless_foreign(records, before_turn="turn-1")
        _write_rollout(target, rewritten)
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item for item in preview.attempts if item.role == "implementer" and item.run_id == source
    ]
    assert any(item.corrected.total_tokens == 20 for item in failed)
    assert any(
        item.classification == "partial" for item in failed if item.corrected.total_tokens == 20
    )
    successor_rows = [
        item for item in preview.attempts if item.role == "implementer" and item.run_id == successor
    ]
    assert any(item.corrected.total_tokens == 70 for item in successor_rows)
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 190
    correction = _sqlite_implementer_correction(scheduler_paths, source)
    assert correction.coverage == "partial"
    assert correction.partial_attempts >= 1
    hidden = tmp_path / "hidden-codex-f27"
    hidden.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(hidden))
    sqlite_only = scheduler_usage(
        source,
        db_path=scheduler_paths["db_path"],
        artifact_root=tmp_path / "missing-artifacts-f27",
    )
    sqlite_correction = [
        item
        for item in sqlite_only.direct.breakdowns
        if item.role == "implementer" and item.stage == "correction"
    ][0]
    assert sqlite_correction.coverage == "partial"
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f27_global_gap_local_ten_stays_partial(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("GLOBAL_BEFORE_FAILURE", "1")
    monkeypatch.setenv(
        "FAILURE_LOCAL_STEPS",
        json.dumps([{"total": usage(140), "last": usage(10)}]),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item for item in preview.attempts if item.role == "implementer" and item.run_id == source
    ]
    local = [item for item in failed if item.corrected.total_tokens == 10]
    assert local
    assert all(item.classification == "partial" for item in local)
    assert any(
        "codex_rollout_global_gap" in item.diagnostics
        or "codex_rollout_attribution_gap" in item.diagnostics
        or "codex_partial_boundary" in item.diagnostics
        for item in local
    )
    successor_rows = [
        item for item in preview.attempts if item.role == "implementer" and item.run_id == successor
    ]
    assert any(item.corrected.total_tokens == 70 for item in successor_rows)
    _publish_rollouts(scheduler_paths, preview)
    correction = _sqlite_implementer_correction(scheduler_paths, source)
    assert correction.coverage == "partial"
    hidden = tmp_path / "hidden-codex-f27-global"
    hidden.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(hidden))
    sqlite_only = scheduler_usage(
        source,
        db_path=scheduler_paths["db_path"],
        artifact_root=tmp_path / "missing-artifacts-f27-global",
    )
    sqlite_correction = [
        item
        for item in sqlite_only.direct.breakdowns
        if item.role == "implementer" and item.stage == "correction"
    ][0]
    assert sqlite_correction.coverage == "partial"
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f27_complete_clean_turn_stays_known(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item for item in preview.attempts if item.role == "implementer" and item.run_id == source
    ]
    assert any(item.corrected.total_tokens == 100 for item in failed)
    assert any(
        item.corrected.total_tokens == 40 and item.classification == "known" for item in failed
    )
    assert _run_implementer_amount(preview, successor) == 70
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 210
    correction = _sqlite_implementer_correction(scheduler_paths, source)
    assert correction.coverage == "complete"
    del blocked


def _sqlite_implementer_initial(paths: dict[str, Path], run_id: str):
    report = scheduler_usage(run_id, db_path=paths["db_path"], artifact_root=paths["artifact_root"])
    rows = [
        item
        for item in report.direct.breakdowns
        if item.role == "implementer" and item.stage == "initial"
    ]
    assert rows
    return rows[0]


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("gap", ["global", "foreign"])
def test_f27_stored_cumulative_is_not_a_turn_contribution(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    gap: str,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    if gap == "global":
        monkeypatch.setenv("GLOBAL_BEFORE_FAILURE", "1")
    else:
        monkeypatch.setenv("COUNTERLESS_FOREIGN_BEFORE", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical and gap == "foreign":
        target = _implementer_rollout()
        records = [
            json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line
        ]
        _write_rollout(target, _insert_counterless_foreign(records, before_turn="turn-1"))
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    source_rows = _implementer_rows(preview, source)
    assert any(
        item.corrected.total_tokens == 100 and item.classification == "known"
        for item in source_rows
    )
    failed = [item for item in source_rows if item.corrected.total_tokens != 100]
    assert failed
    assert all(item.corrected.total_tokens is None for item in failed), [
        (item.corrected.total_tokens, item.classification, item.diagnostics) for item in source_rows
    ]
    assert all(item.classification == "unknown" for item in failed)
    assert 140 not in [item.corrected.total_tokens for item in source_rows]
    assert any(
        "codex_rollout_global_gap" in item.diagnostics
        or "codex_rollout_attribution_gap" in item.diagnostics
        for item in failed
    )
    successor_rows = _implementer_rows(preview, successor)
    assert any(
        item.corrected.total_tokens == 70 and item.classification == "known"
        for item in successor_rows
    )
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 170
    correction = _sqlite_implementer_correction(scheduler_paths, source)
    assert correction.coverage == "unknown"
    assert correction.unknown_attempts >= 1
    del blocked


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
def test_f03_retry_prefix_keeps_local_thirty(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("RETRY_PREFIX", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    stdout = [usage(100), None, None, usage(210) if session_scope else usage(30)]
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    source_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[0])]
    first_rows = _implementer_rows(preview, runs[1])
    second_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[2])]
    assert 100 in source_amounts
    assert None in source_amounts
    assert 80 not in source_amounts
    assert any(
        item.corrected.total_tokens == 30 and item.classification == "partial"
        for item in first_rows
    ), [(item.corrected.total_tokens, item.classification, item.diagnostics) for item in first_rows]
    assert 80 not in [item.corrected.total_tokens for item in first_rows]
    assert second_amounts == [30]
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == 160
    correction = _sqlite_implementer_correction(scheduler_paths, runs[1])
    assert correction.coverage == "partial"
    assert correction.known_total_tokens == 30


@pytest.mark.parametrize("historical", [False, True])
def test_f03_closed_counterless_successor_baseline_publishes_130(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, None, usage(30)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    source_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[0])]
    first_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[1])]
    second_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[2])]
    assert 100 in source_amounts
    assert None in source_amounts
    assert first_amounts == [None]
    assert 80 not in first_amounts
    assert second_amounts == [30]
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == 130
    successor_sqlite = scheduler_usage(
        runs[-1],
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    successor_rows_sqlite = [
        item for item in successor_sqlite.direct.breakdowns if item.role == "implementer"
    ]
    assert successor_rows_sqlite
    assert successor_rows_sqlite[0].known_total_tokens == 30


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
def test_f19_open_predecessor_blocks_whole_turn_forty(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("OPEN_FAILURE", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    stdout = [usage(100), None, None, usage(210) if session_scope else usage(30)]
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    first_rows = _implementer_rows(preview, runs[1])
    second_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[2])]
    assert all(item.corrected.total_tokens != 40 for item in first_rows), [
        (item.corrected.total_tokens, item.classification, item.diagnostics) for item in first_rows
    ]
    assert any(
        item.corrected.total_tokens == 30 and item.classification == "partial"
        for item in first_rows
    )
    assert second_amounts == [30]
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == 200
    correction = _sqlite_implementer_correction(scheduler_paths, runs[1])
    assert correction.coverage == "partial"
    assert correction.known_total_tokens == 30


@pytest.mark.parametrize("historical", [False, True])
def test_f21_later_session_cumulative_restarts_after_gap(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("NO_SUCCESSOR_COUNTERS", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail_after_usage,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(180), usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    unflagged = _preview(scheduler_paths)
    assert _run_implementer_amount(unflagged, runs[-1]) == 30
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    source_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[0])]
    first_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[1])]
    second_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[2])]
    assert 100 in source_amounts
    assert None in source_amounts
    assert first_amounts == [None]
    assert second_amounts == [30], [
        (item.corrected.total_tokens, item.classification, item.diagnostics)
        for item in _implementer_rows(preview, runs[2])
    ]
    assert all(
        "codex_counter_discontinuity" not in item.diagnostics
        for item in _implementer_rows(preview, runs[2])
    )
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == 130
    successor_sqlite = scheduler_usage(
        runs[-1],
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    successor_rows_sqlite = [
        item for item in successor_sqlite.direct.breakdowns if item.role == "implementer"
    ]
    assert successor_rows_sqlite
    assert successor_rows_sqlite[0].known_total_tokens == 30


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
def test_f04_duplicate_notification_is_not_local_zero(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("GLOBAL_BEFORE_FAILURE", "1")
    monkeypatch.setenv("DUP_FAILURE", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    stdout = [usage(100), None, usage(210) if session_scope else usage(70)]
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item for item in _implementer_rows(preview, source) if item.corrected.total_tokens != 100
    ]
    assert failed
    assert all(item.corrected.total_tokens is None for item in failed), [
        (item.corrected.total_tokens, item.classification, item.diagnostics) for item in failed
    ]
    assert all(item.classification == "unknown" for item in failed), [
        (item.corrected.total_tokens, item.classification, item.diagnostics) for item in failed
    ]
    assert 0 not in [item.corrected.total_tokens for item in failed]
    assert _run_implementer_amount(preview, successor) == 70
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 170
    correction = _sqlite_implementer_correction(scheduler_paths, source)
    assert correction.coverage == "unknown"
    assert correction.unknown_attempts >= 1
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f22_later_global_keeps_initial_complete(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("GLOBAL_BEFORE_FAILURE", "1")
    monkeypatch.setenv(
        "FAILURE_LOCAL_STEPS",
        json.dumps([{"total": usage(140), "last": usage(10)}]),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(210)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    initial = [
        item for item in _implementer_rows(preview, source) if item.corrected.total_tokens == 100
    ]
    failed = [
        item for item in _implementer_rows(preview, source) if item.corrected.total_tokens == 10
    ]
    assert initial
    assert all(item.classification == "known" for item in initial), [
        (item.corrected.total_tokens, item.classification, item.diagnostics) for item in initial
    ]
    assert failed
    assert all(item.classification == "partial" for item in failed)
    assert _run_implementer_amount(preview, successor) == 70
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 180
    initial_sqlite = _sqlite_implementer_initial(scheduler_paths, source)
    assert initial_sqlite.coverage == "complete"
    del blocked


def _reasoning_usage(total: int, output: int, reasoning: int) -> dict[str, int]:
    return {
        "input_tokens": total - output,
        "output_tokens": output,
        "total_tokens": total,
        "reasoning_output_tokens": reasoning,
    }


@pytest.mark.parametrize("historical", [False, True])
def test_f03_incompatible_reconstructed_predecessor_does_not_publish_eighty(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical: bool
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail_after_usage,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), usage(90), None, usage(30)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    source_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[0])]
    first_rows = _implementer_rows(preview, runs[1])
    second_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[2])]
    assert 100 in source_amounts
    assert 90 in source_amounts
    assert all(item.corrected.total_tokens != 80 for item in first_rows), [
        (item.corrected.total_tokens, item.classification, item.diagnostics) for item in first_rows
    ]
    assert all(item.corrected.total_tokens is None for item in first_rows)
    assert any(
        "codex_counter_discontinuity" in item.diagnostics
        or "codex_rollout_conflict" in item.diagnostics
        or item.classification in {"unknown", "conflict"}
        for item in first_rows
    )
    assert second_amounts == [30]
    assert any("codex_counter_discontinuity" in item.diagnostics for item in first_rows), [
        (item.corrected.total_tokens, item.classification, item.diagnostics) for item in first_rows
    ]
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == 220
    correction = _sqlite_implementer_correction(scheduler_paths, runs[1])
    assert correction.known_total_tokens != 80
    assert correction.coverage == "unknown"
    hidden = tmp_path / "hidden-codex-f03-reconstructed"
    hidden.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(hidden))
    sqlite_only = scheduler_usage(
        runs[-1],
        db_path=scheduler_paths["db_path"],
        artifact_root=tmp_path / "missing-artifacts-f03-reconstructed",
    )
    assert sqlite_only.recovery_lineage.known_total_tokens == 220


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("variant", ["compatible", "conflict", "reasoning", "zero"])
def test_f07_duplicate_optional_categories_merge_or_conflict(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    variant: str,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    if variant == "reasoning":
        monkeypatch.setenv(
            "LOCAL_COUNTERS",
            json.dumps(
                [
                    _reasoning_usage(100, 10, 2),
                    _reasoning_usage(140, 20, 8),
                    _reasoning_usage(210, 30, 8),
                ]
            ),
        )
        steps = [
            {
                "total": {
                    "input_tokens": 120,
                    "output_tokens": 20,
                    "total_tokens": 140,
                }
            },
            {"total": _reasoning_usage(140, 20, 8)},
        ]
    elif variant == "zero":
        monkeypatch.setenv(
            "LOCAL_COUNTERS",
            json.dumps(
                [
                    {**usage(100), "cached_input_tokens": 0},
                    {**usage(140), "cached_input_tokens": 0},
                    {**usage(210), "cached_input_tokens": 0},
                ]
            ),
        )
        steps = [
            {"total": usage(140)},
            {"total": {**usage(140), "cached_input_tokens": 0}},
        ]
    else:
        monkeypatch.setenv(
            "LOCAL_COUNTERS",
            json.dumps([_cache_usage(100, 5), _cache_usage(140, 20), _cache_usage(210, 20)]),
        )
        first = usage(140) if variant == "compatible" else _cache_usage(140, 10)
        steps = [{"total": first}, {"total": _cache_usage(140, 20)}]
    monkeypatch.setenv("FAILURE_LOCAL_STEPS", json.dumps(steps))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    stdout = (
        [_reasoning_usage(100, 10, 2), None, _reasoning_usage(70, 10, 0)]
        if variant == "reasoning"
        else [usage(100), None, usage(70)]
    )
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps(stdout),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item for item in _implementer_rows(preview, source) if item.corrected.total_tokens != 100
    ]
    assert failed, [
        (item.corrected.total_tokens, item.classification, item.diagnostics)
        for item in _implementer_rows(preview, source)
    ]
    if variant == "conflict":
        assert all(item.corrected.cache_read != 5 for item in failed)
        assert all(
            item.classification in {"unknown", "conflict"} or item.corrected.total_tokens is None
            for item in failed
        )
        if preview.fit_to_publish:
            _publish_rollouts(scheduler_paths, preview)
            correction = _sqlite_implementer_correction(scheduler_paths, source)
            assert correction.coverage != "complete" or correction.known_total_tokens != 40
    else:
        recovered = [item for item in failed if item.corrected.total_tokens == 40]
        assert recovered, [
            (
                item.corrected.total_tokens,
                item.corrected.cache_read,
                item.classification,
                item.diagnostics,
            )
            for item in failed
        ]
        if variant == "compatible":
            assert all(item.corrected.cache_read == 15 for item in recovered)
        elif variant == "zero":
            assert all(item.corrected.cache_read == 0 for item in recovered)
        _publish_rollouts(scheduler_paths, preview)
        hidden = tmp_path / "hidden-codex-f07-dup"
        hidden.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(hidden))
        sqlite_only = scheduler_usage(
            source,
            db_path=scheduler_paths["db_path"],
            artifact_root=tmp_path / "missing-artifacts-f07-dup",
        )
        correction = [
            item
            for item in sqlite_only.direct.breakdowns
            if item.role == "implementer" and item.stage == "correction"
        ][0]
        if variant == "compatible":
            assert correction.categories["cache_read"].known_total == 15
        elif variant == "reasoning":
            assert correction.categories["reasoning_output"].known_total == 6
        else:
            assert correction.categories["cache_read"].known_total == 0
    del blocked


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("open_failure", [False, True])
def test_f19_partial_rollout_does_not_conflict_complete_turn_stdout(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    open_failure: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    if open_failure:
        monkeypatch.setenv("OPEN_FAILURE", "1")
    else:
        monkeypatch.setenv("NO_TARGET", "1")
        monkeypatch.setenv("RETRY_PREFIX", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    unflagged = _preview(scheduler_paths)
    unflagged_rows = _implementer_rows(unflagged, successor)
    assert all(item.original.total_tokens == 70 for item in unflagged_rows)
    if historical or not open_failure:
        assert _run_implementer_amount(unflagged, successor) == 70
    else:
        assert all(item.corrected.total_tokens is None for item in unflagged_rows)
        assert any("codex_scope_changed" in item.diagnostics for item in unflagged_rows)
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    successor_rows = _implementer_rows(preview, successor)
    assert all("codex_rollout_conflict" not in item.diagnostics for item in successor_rows), [
        (item.corrected.total_tokens, item.classification, item.diagnostics)
        for item in successor_rows
    ]
    assert any(
        item.corrected.total_tokens == 70 and item.classification == "known"
        for item in successor_rows
    )
    assert all(item.corrected.total_tokens != 60 for item in successor_rows)
    _publish_rollouts(scheduler_paths, preview)
    report = scheduler_usage(
        successor,
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    successor_sqlite = [item for item in report.direct.breakdowns if item.role == "implementer"]
    assert successor_sqlite
    assert successor_sqlite[0].known_total_tokens == 70
    assert successor_sqlite[0].coverage == "complete"
    del blocked


@pytest.mark.parametrize("historical", [False, True])
def test_f19_partial_proof_exceeding_complete_stdout_conflicts(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("RETRY_PREFIX", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(50)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    successor_rows = _implementer_rows(preview, successor)
    assert any(
        item.classification == "conflict" or "codex_rollout_conflict" in item.diagnostics
        for item in successor_rows
    ), [
        (item.corrected.total_tokens, item.classification, item.diagnostics)
        for item in successor_rows
    ]
    assert all(item.corrected.total_tokens != 60 for item in successor_rows)
    if preview.fit_to_publish:
        _publish_rollouts(scheduler_paths, preview)
        report = scheduler_usage(
            successor,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
        successor_sqlite = [item for item in report.direct.breakdowns if item.role == "implementer"]
        assert successor_sqlite
        assert successor_sqlite[0].known_total_tokens != 60
        assert (
            successor_sqlite[0].coverage != "complete"
            or successor_sqlite[0].known_total_tokens != 50
        )
    del blocked


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
@pytest.mark.parametrize("with_last", [False, True])
def test_f28_session_keeps_local_last_after_counterless_predecessor(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
    with_last: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    if with_last:
        monkeypatch.setenv("LAST_USAGE", "10")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    stdout = [usage(100), None, None, usage(210) if session_scope else usage(30)]
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    first_rows = _implementer_rows(preview, runs[1])
    second_amounts = [item.corrected.total_tokens for item in _implementer_rows(preview, runs[2])]
    if with_last:
        assert any(
            item.corrected.total_tokens == 10 and item.classification == "partial"
            for item in first_rows
        ), [
            (item.corrected.total_tokens, item.classification, item.diagnostics)
            for item in first_rows
        ]
        expected_lineage = 140
    else:
        assert all(item.corrected.total_tokens is None for item in first_rows)
        expected_lineage = 130
    assert second_amounts == [30]
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == expected_lineage
    if with_last:
        correction = _sqlite_implementer_correction(scheduler_paths, runs[1])
        assert correction.coverage == "partial"
        assert correction.known_total_tokens == 10


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("explicit_turn", [False, True])
def test_f02_wrong_model_bootstrap_cannot_authorize_failure_seventy(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    explicit_turn: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("BOOTSTRAP_WRONG_MODEL", "1")
    monkeypatch.setenv(
        "LOCAL_COUNTERS",
        json.dumps([usage(70), usage(140), usage(210)]),
    )
    if explicit_turn:
        monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    source_rows = _implementer_rows(preview, source)
    failure_rows = [item for item in source_rows if item.stage == "correction"]
    successor_amounts = [
        item.corrected.total_tokens for item in _implementer_rows(preview, successor)
    ]
    assert any(item.corrected.total_tokens == 100 for item in source_rows)
    assert all(item.corrected.total_tokens != 70 for item in failure_rows), [
        (item.corrected.total_tokens, item.classification, item.diagnostics)
        for item in failure_rows
    ]
    assert successor_amounts == [70]
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 170
    correction = _sqlite_implementer_correction(scheduler_paths, source)
    assert correction.known_total_tokens != 70
    hidden = tmp_path / "hidden-codex-f02-model"
    hidden.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(hidden))
    sqlite_only = scheduler_usage(
        successor,
        db_path=scheduler_paths["db_path"],
        artifact_root=tmp_path / "missing-artifacts-f02-model",
    )
    assert sqlite_only.recovery_lineage.known_total_tokens == 170
    del blocked


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
def test_f03_reconstructed_baseline_revalidates_last_usage_fifty(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("LAST_USAGE", "50")
    monkeypatch.setenv("LAST_USAGE_COUNTER", "2")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail_after_usage,fail,success")
    stdout = (
        [usage(100), usage(140), None, usage(210)]
        if session_scope
        else [usage(100), usage(40), None, usage(30)]
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    second_rows = _implementer_rows(preview, runs[1])
    assert all(item.corrected.total_tokens != 40 for item in second_rows), [
        (item.corrected.total_tokens, item.classification, item.diagnostics) for item in second_rows
    ]
    assert all(item.corrected.total_tokens is None for item in second_rows)
    assert any(
        item.classification in {"unknown", "conflict"}
        or "codex_counter_discontinuity" in item.diagnostics
        or "codex_rollout_conflict" in item.diagnostics
        or "codex_rollout_attribution_gap" in item.diagnostics
        for item in second_rows
    )
    successor_amounts = [
        item.corrected.total_tokens for item in _implementer_rows(preview, runs[2])
    ]
    assert successor_amounts == [30]
    _publish_rollouts(scheduler_paths, preview)
    correction = _sqlite_implementer_correction(scheduler_paths, runs[1])
    assert correction.known_total_tokens != 40
    assert correction.coverage == "unknown"
    assert _lineage_total(scheduler_paths, runs[-1]) == 170
    hidden = tmp_path / "hidden-codex-f03-last-fifty"
    hidden.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(hidden))
    sqlite_only = scheduler_usage(
        runs[-1],
        db_path=scheduler_paths["db_path"],
        artifact_root=tmp_path / "missing-artifacts-f03-last-fifty",
    )
    assert sqlite_only.recovery_lineage.known_total_tokens == 170


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("category", ["cache", "reasoning"])
def test_f19_partial_cache_subset_keeps_complete_turn_seventy(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    category: str,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("RETRY_PREFIX", "1")
    if category == "cache":
        monkeypatch.setenv(
            "LOCAL_COUNTERS",
            json.dumps([_cache_usage(100, 5), usage(140), _cache_usage(210, 20)]),
        )
        monkeypatch.setenv("RETRY_PREFIX_COUNTERS", json.dumps(_cache_usage(150, 10)))
        stdout = [_cache_usage(100, 5), None, {**usage(70), "cached_input_tokens": 15}]
        expected_category = "cache_read"
        expected_known = 15
    else:
        monkeypatch.setenv(
            "LOCAL_COUNTERS",
            json.dumps(
                [
                    _reasoning_usage(100, 10, 2),
                    _reasoning_usage(140, 20, 4),
                    _reasoning_usage(210, 30, 12),
                ]
            ),
        )
        monkeypatch.setenv(
            "RETRY_PREFIX_COUNTERS",
            json.dumps(_reasoning_usage(150, 22, 6)),
        )
        stdout = [
            _reasoning_usage(100, 10, 2),
            None,
            _reasoning_usage(70, 10, 8),
        ]
        expected_category = "reasoning_output"
        expected_known = 8
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    successor_rows = _implementer_rows(preview, successor)
    assert all("codex_rollout_conflict" not in item.diagnostics for item in successor_rows), [
        (item.corrected.total_tokens, item.classification, item.diagnostics)
        for item in successor_rows
    ]
    assert any(
        item.corrected.total_tokens == 70 and item.classification == "known"
        for item in successor_rows
    )
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 170
    report = scheduler_usage(
        successor,
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    successor_sqlite = [item for item in report.direct.breakdowns if item.role == "implementer"]
    assert successor_sqlite
    assert successor_sqlite[0].known_total_tokens == 70
    assert successor_sqlite[0].categories[expected_category].known_total == expected_known
    hidden = tmp_path / "hidden-codex-f19-subset"
    hidden.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(hidden))
    sqlite_only = scheduler_usage(
        successor,
        db_path=scheduler_paths["db_path"],
        artifact_root=tmp_path / "missing-artifacts-f19-subset",
    )
    sqlite_rows = [item for item in sqlite_only.direct.breakdowns if item.role == "implementer"]
    assert sqlite_rows[0].categories[expected_category].known_total == expected_known
    del blocked


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
@pytest.mark.parametrize("variant", ["repeat_last", "conflict_third"])
@pytest.mark.parametrize("category", ["cache", "reasoning", "zero"])
def test_f07_repeated_quota_keeps_merged_optional_categories(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
    variant: str,
    category: str,
) -> None:
    if variant == "conflict_third" and category != "cache":
        pytest.skip("conflict third notification is covered on cache")
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    if category == "reasoning":
        monkeypatch.setenv(
            "LOCAL_COUNTERS",
            json.dumps(
                [
                    _reasoning_usage(100, 10, 2),
                    _reasoning_usage(140, 20, 8),
                    _reasoning_usage(210, 30, 8),
                ]
            ),
        )
        last = {"input_tokens": 30, "output_tokens": 10, "total_tokens": 40}
        steps = [
            {
                "total": {
                    "input_tokens": 120,
                    "output_tokens": 20,
                    "total_tokens": 140,
                },
                "last": last,
            },
            {"total": _reasoning_usage(140, 20, 8), "last": last},
        ]
        stdout = (
            [_reasoning_usage(100, 10, 2), None, _reasoning_usage(210, 30, 8)]
            if session_scope
            else [_reasoning_usage(100, 10, 2), None, _reasoning_usage(70, 10, 0)]
        )
        expected_category = "reasoning_output"
        expected_known = 6
    elif category == "zero":
        zero = {**usage(100), "cached_input_tokens": 0}
        monkeypatch.setenv(
            "LOCAL_COUNTERS",
            json.dumps(
                [
                    zero,
                    {**usage(140), "cached_input_tokens": 0},
                    {**usage(210), "cached_input_tokens": 0},
                ]
            ),
        )
        steps = [
            {"total": usage(140), "last": usage(40)},
            {"total": {**usage(140), "cached_input_tokens": 0}, "last": usage(40)},
        ]
        stdout = (
            [zero, None, {**usage(210), "cached_input_tokens": 0}]
            if session_scope
            else [zero, None, usage(70)]
        )
        expected_category = "cache_read"
        expected_known = 0
    else:
        monkeypatch.setenv(
            "LOCAL_COUNTERS",
            json.dumps([_cache_usage(100, 5), _cache_usage(140, 20), _cache_usage(210, 20)]),
        )
        steps = [
            {"total": usage(140), "last": usage(40)},
            {"total": _cache_usage(140, 20), "last": usage(40)},
        ]
        stdout = (
            [_cache_usage(100, 5), None, _cache_usage(210, 20)]
            if session_scope
            else [_cache_usage(100, 5), None, usage(70)]
        )
        expected_category = "cache_read"
        expected_known = 15
    if variant == "conflict_third":
        steps.append({"total": _cache_usage(140, 10)})
    monkeypatch.setenv("FAILURE_LOCAL_STEPS", json.dumps(steps))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item for item in _implementer_rows(preview, source) if item.corrected.total_tokens != 100
    ]
    successor_rows = _implementer_rows(preview, successor)
    if variant == "repeat_last":
        recovered = [item for item in failed if item.corrected.total_tokens == 40]
        assert recovered, [
            (
                item.corrected.total_tokens,
                item.corrected.cache_read,
                item.classification,
                item.diagnostics,
            )
            for item in failed
        ]
        if category == "cache":
            assert all(item.corrected.cache_read == 15 for item in recovered)
        _publish_rollouts(scheduler_paths, preview)
        hidden = tmp_path / "hidden-codex-f07-repeat"
        hidden.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(hidden))
        sqlite_only = scheduler_usage(
            source,
            db_path=scheduler_paths["db_path"],
            artifact_root=tmp_path / "missing-artifacts-f07-repeat",
        )
        correction = [
            item
            for item in sqlite_only.direct.breakdowns
            if item.role == "implementer" and item.stage == "correction"
        ][0]
        assert correction.categories[expected_category].known_total == expected_known
    else:
        assert all(item.corrected.cache_read != 5 for item in failed)
        assert all(item.corrected.cache_read != 10 for item in successor_rows)
        assert all(
            item.classification in {"unknown", "conflict"} or item.corrected.total_tokens is None
            for item in failed
        )
        if preview.fit_to_publish:
            _publish_rollouts(scheduler_paths, preview)
            correction = _sqlite_implementer_correction(scheduler_paths, source)
            assert correction.coverage != "complete" or correction.known_total_tokens != 40
    del blocked


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
def test_f28_two_local_measurements_keep_partial_twenty(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv(
        "LOCAL_STEPS_BY_COUNTER",
        json.dumps(
            {
                "2": [
                    {"total": usage(170), "last": usage(10)},
                    {"total": usage(180), "last": usage(10)},
                ]
            }
        ),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    stdout = [usage(100), None, None, usage(210) if session_scope else usage(30)]
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    first_rows = _implementer_rows(preview, runs[1])
    second_rows = _implementer_rows(preview, runs[2])
    assert any(
        item.corrected.total_tokens == 20 and item.classification == "partial"
        for item in first_rows
    ), [(item.corrected.total_tokens, item.classification, item.diagnostics) for item in first_rows]
    assert all(item.corrected.total_tokens != 10 for item in first_rows)
    assert [item.corrected.total_tokens for item in second_rows] == [30]
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == 150
    correction = _sqlite_implementer_correction(scheduler_paths, runs[1])
    assert correction.coverage == "partial"
    assert correction.known_total_tokens == 20


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
def test_f28_open_second_failure_keeps_partial_ten(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("OPEN_SECOND", "1")
    monkeypatch.setenv("LAST_USAGE", "10")
    monkeypatch.setenv("LAST_USAGE_COUNTER", "2")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    stdout = [usage(100), None, None, usage(210) if session_scope else usage(30)]
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    first_rows = _implementer_rows(preview, runs[1])
    second_rows = _implementer_rows(preview, runs[2])
    second_amounts = [item.corrected.total_tokens for item in second_rows]
    assert any(
        item.corrected.total_tokens == 10 and item.classification == "partial"
        for item in first_rows
    ), [(item.corrected.total_tokens, item.classification, item.diagnostics) for item in first_rows]
    if session_scope:
        assert all(item.corrected.total_tokens != 30 for item in second_rows), [
            (item.corrected.total_tokens, item.classification, item.diagnostics)
            for item in second_rows
        ]
        assert all(
            item.classification != "known" or item.corrected.total_tokens != 30
            for item in second_rows
        )
        expected_lineage = 110
    else:
        assert second_amounts == [30]
        expected_lineage = 140
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == expected_lineage
    correction = _sqlite_implementer_correction(scheduler_paths, runs[1])
    assert correction.coverage == "partial"
    assert correction.known_total_tokens == 10


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("bootstrap_only", [False, True])
def test_f02_out_of_window_task_cannot_enrich_stdout_cache(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    bootstrap_only: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    if bootstrap_only:
        monkeypatch.setenv("BOOTSTRAP_ROLLOUT_TIMESTAMP", "2025-01-01T00:00:00+00:00")
    else:
        monkeypatch.setenv("ROLLOUT_TIMESTAMP", "2025-01-01T00:00:00+00:00")
    monkeypatch.setenv(
        "LOCAL_COUNTERS",
        json.dumps([_cache_usage(100, 5), _cache_usage(140, 20), _cache_usage(210, 30)]),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps([usage(100), None, usage(70)]),
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    source_rows = _implementer_rows(preview, source)
    bootstrap_rows = [item for item in source_rows if item.stage == "initial"]
    assert any(item.corrected.total_tokens == 100 for item in bootstrap_rows), [
        (
            item.corrected.total_tokens,
            item.corrected.cache_read,
            item.classification,
            item.diagnostics,
        )
        for item in bootstrap_rows
    ]
    assert all(item.corrected.cache_read != 5 for item in bootstrap_rows), [
        (item.corrected.cache_read, item.classification, item.diagnostics)
        for item in bootstrap_rows
    ]
    assert any("codex_rollout_unverified" in item.diagnostics for item in bootstrap_rows)
    successor_amounts = [
        item.corrected.total_tokens for item in _implementer_rows(preview, successor)
    ]
    if not bootstrap_only:
        assert successor_amounts == [70]
    _publish_rollouts(scheduler_paths, preview)
    initial = _sqlite_implementer_initial(scheduler_paths, source)
    assert initial.known_total_tokens == 100
    assert initial.categories["cache_read"].known_total != 5
    hidden = tmp_path / "hidden-codex-f02-window"
    hidden.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(hidden))
    sqlite_only = scheduler_usage(
        source,
        db_path=scheduler_paths["db_path"],
        artifact_root=tmp_path / "missing-artifacts-f02-window",
    )
    sqlite_initial = [
        item
        for item in sqlite_only.direct.breakdowns
        if item.role == "implementer" and item.stage == "initial"
    ][0]
    assert sqlite_initial.known_total_tokens == 100
    assert sqlite_initial.categories["cache_read"].known_total != 5
    del blocked


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
@pytest.mark.parametrize("first_last", [50, 30])
def test_f03_first_local_last_usage_revalidates_reconstructed_base(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
    first_last: int,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv(
        "LOCAL_STEPS_BY_COUNTER",
        json.dumps(
            {
                "2": [
                    {"total": usage(170), "last": usage(first_last)},
                    {"total": usage(180), "last": usage(10)},
                ]
            }
        ),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail_after_usage,fail,success")
    stdout = (
        [usage(100), usage(140), None, usage(210)]
        if session_scope
        else [usage(100), usage(40), None, usage(30)]
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    second_rows = _implementer_rows(preview, runs[1])
    successor_amounts = [
        item.corrected.total_tokens for item in _implementer_rows(preview, runs[2])
    ]
    assert successor_amounts == [30]
    if first_last == 50:
        assert all(item.corrected.total_tokens != 40 for item in second_rows), [
            (item.corrected.total_tokens, item.classification, item.diagnostics)
            for item in second_rows
        ]
        assert any(item.corrected.total_tokens == 10 for item in second_rows), [
            (item.corrected.total_tokens, item.classification, item.diagnostics)
            for item in second_rows
        ]
        expected_lineage = 180
        expected_partial = 10
    else:
        assert any(
            item.corrected.total_tokens == 40 and item.classification == "known"
            for item in second_rows
        ), [
            (item.corrected.total_tokens, item.classification, item.diagnostics)
            for item in second_rows
        ]
        expected_lineage = 210
        expected_partial = 40
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == expected_lineage
    correction = _sqlite_implementer_correction(scheduler_paths, runs[1])
    assert correction.known_total_tokens == expected_partial
    hidden = tmp_path / "hidden-codex-f03-first-last"
    hidden.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(hidden))
    sqlite_only = scheduler_usage(
        runs[-1],
        db_path=scheduler_paths["db_path"],
        artifact_root=tmp_path / "missing-artifacts-f03-first-last",
    )
    assert sqlite_only.recovery_lineage.known_total_tokens == expected_lineage


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("category", ["cache", "reasoning", "zero", "conflict"])
def test_f07_duplicate_optional_categories_are_order_independent(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
    reverse: bool,
    category: str,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    if category == "reasoning":
        first = {
            "total": {
                "input_tokens": 160,
                "output_tokens": 20,
                "total_tokens": 180,
            },
            "last": {
                "input_tokens": 8,
                "output_tokens": 2,
                "total_tokens": 10,
                "reasoning_output_tokens": 1,
            },
        }
        second = {
            "total": _reasoning_usage(180, 20, 4),
            "last": first["last"],
        }
        expected_category = "reasoning_output"
        expected_known = 1
    elif category == "zero":
        first = {"total": usage(180), "last": {**usage(10), "cached_input_tokens": 0}}
        second = {
            "total": {**usage(180), "cached_input_tokens": 0},
            "last": first["last"],
        }
        expected_category = "cache_read"
        expected_known = 0
    elif category == "conflict":
        first = {"total": usage(180), "last": _cache_usage(10, 3)}
        second = {"total": _cache_usage(180, 23), "last": _cache_usage(10, 3)}
        conflict = {"total": _cache_usage(180, 10), "last": _cache_usage(10, 3)}
        expected_category = "cache_read"
        expected_known = None
    else:
        first = {"total": usage(180), "last": _cache_usage(10, 3)}
        second = {"total": _cache_usage(180, 23), "last": _cache_usage(10, 3)}
        expected_category = "cache_read"
        expected_known = 3
    steps = [second, first] if reverse else [first, second]
    if category == "conflict":
        steps.append(conflict)
    monkeypatch.setenv("LOCAL_STEPS_BY_COUNTER", json.dumps({"2": steps}))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    stdout = [usage(100), None, None, usage(210) if session_scope else usage(30)]
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    second_rows = _implementer_rows(preview, runs[1])
    if category == "conflict":
        assert all(
            item.classification in {"unknown", "conflict"} or item.corrected.total_tokens is None
            for item in second_rows
        ), [
            (item.corrected.total_tokens, item.classification, item.diagnostics)
            for item in second_rows
        ]
        if preview.fit_to_publish:
            _publish_rollouts(scheduler_paths, preview)
            correction = _sqlite_implementer_correction(scheduler_paths, runs[1])
            assert correction.coverage != "complete" or correction.known_total_tokens != 10
        return
    recovered = [item for item in second_rows if item.corrected.total_tokens == 10]
    assert recovered, [
        (
            item.corrected.total_tokens,
            item.corrected.cache_read,
            item.classification,
            item.diagnostics,
        )
        for item in second_rows
    ]
    if category == "cache":
        assert all(item.corrected.cache_read == 3 for item in recovered)
    _publish_rollouts(scheduler_paths, preview)
    hidden = tmp_path / "hidden-codex-f07-order"
    hidden.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(hidden))
    sqlite_only = scheduler_usage(
        runs[1],
        db_path=scheduler_paths["db_path"],
        artifact_root=tmp_path / "missing-artifacts-f07-order",
    )
    correction = [
        item
        for item in sqlite_only.direct.breakdowns
        if item.role == "implementer" and item.stage == "correction"
    ][0]
    assert correction.known_total_tokens == 10
    assert correction.categories[expected_category].known_total == expected_known


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("session_scope", [False, True])
def test_f28_open_two_measurements_keep_partial_twenty(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 180, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("NO_TARGET", "1")
    monkeypatch.setenv("OPEN_SECOND", "1")
    monkeypatch.setenv(
        "LOCAL_STEPS_BY_COUNTER",
        json.dumps(
            {
                "2": [
                    {"total": usage(170), "last": usage(10)},
                    {"total": usage(180), "last": usage(10)},
                ]
            }
        ),
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,fail,success")
    stdout = [usage(100), None, None, usage(210) if session_scope else usage(30)]
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    runs = _drive_forced_successors(tick, source, clock, 2)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    first_rows = _implementer_rows(preview, runs[1])
    second_rows = _implementer_rows(preview, runs[2])
    assert any(
        item.corrected.total_tokens == 20 and item.classification == "partial"
        for item in first_rows
    ), [(item.corrected.total_tokens, item.classification, item.diagnostics) for item in first_rows]
    assert all(item.corrected.total_tokens != 10 for item in first_rows)
    if session_scope:
        assert all(item.corrected.total_tokens != 30 for item in second_rows), [
            (item.corrected.total_tokens, item.classification, item.diagnostics)
            for item in second_rows
        ]
        expected_lineage = 120
    else:
        assert [item.corrected.total_tokens for item in second_rows] == [30]
        expected_lineage = 150
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, runs[-1]) == expected_lineage
    correction = _sqlite_implementer_correction(scheduler_paths, runs[1])
    assert correction.coverage == "partial"
    assert correction.known_total_tokens == 20


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize(
    ("session_scope", "with_stdout"), [(False, False), (True, False), (True, True)]
)
def test_f28_foreign_model_keeps_both_local_increments(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical: bool,
    session_scope: bool,
    with_stdout: bool,
) -> None:
    if historical:
        _simulate_pre_31_2(monkeypatch)
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", [100, 140, 210])
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    monkeypatch.setenv("FOREIGN_MODEL", "1")
    monkeypatch.setenv(
        "FAILURE_LOCAL_STEPS",
        json.dumps(
            [
                {"total": usage(140), "last": usage(10)},
                {"total": usage(150), "last": usage(10)},
            ]
        ),
    )
    failure = "fail_after_usage" if with_stdout else "fail"
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", f"success,{failure},success")
    stdout = [usage(100), usage(150) if with_stdout else None, usage(210 if session_scope else 60)]
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, scheduler_paths)
    start_run(source, db_path=scheduler_paths["db_path"])
    clock = datetime(2026, 10, 14, 12, tzinfo=UTC) if historical else datetime.now(UTC)
    tick = _tick(
        git_repo,
        scheduler_paths,
        now_factory=(lambda: datetime(2026, 10, 14, 12, tzinfo=UTC))
        if historical
        else (lambda: datetime.now(UTC)),
    )
    blocked = _drive_until_blocked(tick, source)
    successor = (
        ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: clock)
        .retry(source, force=True)
        .run_id
    )
    _run_until(tick, successor, "completed", limit=160)
    if historical:
        _align_rollout_clock()
    _checkpoint(scheduler_paths["db_path"])
    if historical:
        _make_historical(scheduler_paths["db_path"])
        _checkpoint(scheduler_paths["db_path"])
    preview = _preview_rollouts(scheduler_paths)
    failed = [
        item for item in _implementer_rows(preview, source) if item.corrected.total_tokens != 100
    ]
    successor_amounts = [
        item.corrected.total_tokens for item in _implementer_rows(preview, successor)
    ]
    assert any(
        item.corrected.total_tokens == 20 and item.classification == "partial" for item in failed
    ), [(item.corrected.total_tokens, item.classification, item.diagnostics) for item in failed]
    assert all(item.corrected.total_tokens != 10 for item in failed)
    assert successor_amounts == [60]
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 180
    correction = _sqlite_implementer_correction(scheduler_paths, source)
    assert correction.coverage == "partial"
    assert correction.known_total_tokens == 20
    del blocked


def _run_local_steps(
    git_repo,
    paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    *,
    steps,
    stdout,
    historical=False,
    totals=None,
):
    """Exercise launch through settlement with one or two failed corrections."""
    if historical:
        _simulate_pre_31_2(monkeypatch)
    failures = len(stdout) - 2
    if totals is None:
        totals = [100, 140, 180, 210] if failures == 2 else [100, 140, 210]
    _with_rollouts(fake_clis, monkeypatch, tmp_path, "IMPLEMENTER", totals)
    monkeypatch.setenv("EXPLICIT_TURN", "1")
    if failures == 2:
        monkeypatch.setenv("NO_TARGET", "1")
    modes = ["fail_after_usage" if amount is not None else "fail" for amount in stdout[1:-1]]
    monkeypatch.setenv("LOCAL_STEPS_BY_COUNTER", json.dumps(steps))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", ",".join(["success", *modes, "success"]))
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps(stdout))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    source = _submit(git_repo, paths)
    start_run(source, db_path=paths["db_path"])

    def now():
        return datetime.fromisoformat(_CLOCK) if historical else datetime.now(UTC)

    tick = _tick(git_repo, paths, now_factory=now)
    runs = _drive_forced_successors(tick, source, now(), failures)
    _checkpoint(paths["db_path"])
    if historical:
        _align_rollout_clock()
        _make_historical(paths["db_path"])
        _checkpoint(paths["db_path"])
    return runs


@pytest.mark.parametrize("historical", [True, False], ids=["hist", "selected"])
@pytest.mark.parametrize("session_scope", [False, True], ids=["turn", "session"])
def test_f03_local_rollback_cannot_overlap_predecessor(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical, session_scope
):
    if not session_scope:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    source, failed, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        steps={"2": [{"total": usage(n), "last": usage(10)} for n in (150, 180)]},
        stdout=[
            usage(100),
            usage(170 if session_scope else 70),
            None,
            usage(210 if session_scope else 30),
        ],
    )
    preview = _preview_rollouts(scheduler_paths)
    assert sorted(a.corrected.total_tokens for a in _implementer_rows(preview, source)) == [70, 100]
    (disputed,) = _implementer_rows(preview, failed)
    assert disputed.corrected.total_tokens is None
    assert "codex_counter_discontinuity" in disputed.diagnostics
    assert _run_implementer_amount(preview, successor) == 30
    _publish_rollouts(scheduler_paths, preview)
    assert _sqlite_implementer_correction(scheduler_paths, failed).known_total_tokens is None
    assert _sqlite_implementer_correction(scheduler_paths, successor).known_total_tokens == 30
    assert _lineage_total(scheduler_paths, successor) == 200


@pytest.mark.parametrize(
    "duplicate", [None, 0, 1], ids=["single", "duplicate-init", "duplicate-failed"]
)
def test_f04_repeated_last_preserves_task_base(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, duplicate
):
    source, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={
            str(i): [{"total": usage(n), "last": usage(10)}] * (2 if duplicate == i else 1)
            for i, n in enumerate((100, 140))
        },
        stdout=[usage(100), None, usage(210)],
    )
    assert _sqlite_implementer_initial(scheduler_paths, source).known_total_tokens == 100
    assert _sqlite_implementer_correction(scheduler_paths, source).known_total_tokens == 40
    assert _lineage_total(scheduler_paths, successor) == 210
    plain = _preview(scheduler_paths)
    recovered = _preview_rollouts(scheduler_paths)
    for preview in (plain, recovered):
        assert {a.stage: a.corrected.total_tokens for a in _implementer_rows(preview, source)} == {
            "initial": 100,
            "correction": 40,
        }
        assert _run_implementer_amount(preview, successor) == 70
    _publish_rollouts(scheduler_paths, recovered)
    assert _lineage_total(scheduler_paths, successor) == 210


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("conflict", [False, True], ids=["cache", "conflict"])
@pytest.mark.parametrize("historical", [True, False], ids=["hist", "selected"])
def test_f07_last_usage_is_order_independent(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, reverse, conflict, historical
):
    total = usage(180) if conflict else _cache_usage(180, 23)
    increments = [usage(10), usage(50)] if conflict else [_cache_usage(10, 3), usage(10)]
    if reverse:
        increments.reverse()
    source, failed, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        steps={"2": [{"total": total, "last": last} for last in increments]},
        stdout=[usage(100), None, None, usage(210)],
    )
    preview = _preview_rollouts(scheduler_paths)
    assert {a.stage: a.corrected.total_tokens for a in _implementer_rows(preview, source)} == {
        "initial": 100,
        "correction": None,
    }
    (recovered,) = _implementer_rows(preview, failed)
    expected = (None, None) if conflict else (10, 3)
    assert (recovered.corrected.total_tokens, recovered.corrected.cache_read) == expected
    assert recovered.classification == ("unknown" if conflict else "partial")
    assert _run_implementer_amount(preview, successor) == 30
    _publish_rollouts(scheduler_paths, preview)
    row = _sqlite_implementer_correction(scheduler_paths, failed)
    assert (row.known_total_tokens, row.categories["cache_read"].known_total) == expected
    assert _lineage_total(scheduler_paths, successor) == (130 if conflict else 140)


@pytest.mark.parametrize("historical", [True, False], ids=["hist", "selected"])
@pytest.mark.parametrize(
    ("totals", "matching", "turn", "partial", "following", "lineage"),
    [
        ((150, 180), True, False, None, 30, 200),
        ((150, 160), False, False, None, None, 170),
        ((150, 180, 190), False, False, 10, 20, 200),
        ((150, 180, 190), True, False, 10, 20, 200),
        ((150, 180, 190), False, True, 10, 20, 200),
    ],
    ids=["stdout", "regressed-close", "suffix", "suffix-stdout", "suffix-turn"],
)
def test_f03_rollback_boundaries(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical,
    totals,
    matching,
    turn,
    partial,
    following,
    lineage,
):
    if turn:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    source, failed, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        steps={"2": [{"total": usage(n), "last": usage(10)} for n in totals]},
        stdout=[
            usage(100),
            usage(70 if turn else 170),
            usage(totals[-1]) if matching else None,
            usage(20 if turn else 210),
        ],
    )
    preview = _preview_rollouts(scheduler_paths)
    (first,) = _implementer_rows(preview, failed)
    (next_row,) = _implementer_rows(preview, successor)
    _publish_rollouts(scheduler_paths, preview)
    actual = (
        _sqlite_implementer_correction(scheduler_paths, failed).known_total_tokens,
        _sqlite_implementer_correction(scheduler_paths, successor).known_total_tokens,
        _lineage_total(scheduler_paths, successor),
    )
    assert actual == (partial, following, lineage)
    assert (first.corrected.total_tokens, next_row.corrected.total_tokens) == (partial, following)
    assert first.classification == ("unknown" if partial is None else "partial")
    assert _sqlite_implementer_correction(scheduler_paths, source).known_total_tokens == 70


@pytest.mark.parametrize("increments", [(0, 10), (10, 0)])
def test_f04_zero_with_carried_quota(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, increments
):
    source, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={
            "0": [{"total": usage(100), "last": usage(10)}],
            "1": [{"total": usage(100), "last": usage(n)} for n in increments],
        },
        stdout=[usage(100), None, usage(210)],
    )

    def amounts():
        return (
            _sqlite_implementer_correction(scheduler_paths, source).known_total_tokens,
            _sqlite_implementer_correction(scheduler_paths, successor).known_total_tokens,
            _lineage_total(scheduler_paths, successor),
        )

    live = amounts()
    plain = _preview(scheduler_paths)
    recovered = _preview_rollouts(scheduler_paths)
    _publish_rollouts(scheduler_paths, recovered)
    assert (live, amounts()) == ((0, 110, 210), (0, 110, 210))
    for preview in (plain, recovered):
        assert {a.stage: a.corrected.total_tokens for a in _implementer_rows(preview, source)} == {
            "initial": 100,
            "correction": 0,
        }
        assert _run_implementer_amount(preview, successor) == 110


@pytest.mark.parametrize("historical", [True, False], ids=["hist", "selected"])
@pytest.mark.parametrize("turn", [True, False], ids=["turn", "session"])
@pytest.mark.parametrize("conflict", [True, False], ids=["conflict", "cache"])
@pytest.mark.parametrize("reverse", [True, False])
def test_f07_sparse_notices(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical, turn, conflict, reverse
):
    if turn:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    steps = [
        {"total": usage(180), "last": usage(10) if conflict else _cache_usage(10, 3)},
        {"total": usage(180), "last": usage(50 if conflict else 10)},
    ]
    if conflict:
        steps[1]["total"].pop("total_tokens")
    _, failed, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        steps={"2": steps[::-1] if reverse else steps},
        stdout=[usage(100), None, None, usage(30 if turn else 210)],
    )
    preview = _preview_rollouts(scheduler_paths)
    (recovered,) = _implementer_rows(preview, failed)
    _publish_rollouts(scheduler_paths, preview)
    row = _sqlite_implementer_correction(scheduler_paths, failed)
    expected = (None, None, 130) if conflict else (10, 3, 140)
    assert (
        row.known_total_tokens,
        row.categories["cache_read"].known_total,
        _lineage_total(scheduler_paths, successor),
    ) == expected
    assert (recovered.corrected.total_tokens, recovered.corrected.cache_read) == expected[:2]
    assert recovered.classification == ("unknown" if conflict else "partial")
    assert _run_implementer_amount(preview, successor) == 30
    if not turn:
        assert recovered.observed_cumulative.cache_read is None


@pytest.mark.parametrize("historical", [True, False], ids=["hist", "selected"])
@pytest.mark.parametrize("turn", [True, False], ids=["turn", "session"])
def test_f03_rollback_before_global_advance(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical, turn
):
    if turn:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    # The fake emits AFTER_CLOSE for the task configured with total 140.
    monkeypatch.setenv("AFTER_CLOSE", json.dumps({"total_token_usage": usage(190)}))
    source, failed, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        totals=[100, 125, 140, 210],
        historical=historical,
        steps={
            "2": [{"total": usage(n), "last": usage(10)} for n in (150, 180)],
            "3": [{"total": usage(210), "last": usage(20)}],
        },
        stdout=[usage(100), usage(70 if turn else 170), None, usage(20 if turn else 210)],
    )
    preview = _preview_rollouts(scheduler_paths)
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 190
    assert _sqlite_implementer_correction(scheduler_paths, source).known_total_tokens == 70
    assert _sqlite_implementer_correction(scheduler_paths, failed).known_total_tokens is None
    assert _sqlite_implementer_correction(scheduler_paths, successor).known_total_tokens == 20
    assert _run_implementer_amount(preview, failed) is None
    assert _run_implementer_amount(preview, successor) == 20


@pytest.mark.parametrize("quota_first", [True, False])
def test_f04_carried_quota_enriches_zero_endpoint(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, quota_first
):
    quota = {"total": _cache_usage(100, 5), "last": usage(10)}
    zero = {"total": usage(100), "last": usage(0)}
    source, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={
            "0": [{"total": usage(100), "last": usage(10)}],
            "1": [quota, zero] if quota_first else [zero, quota],
            "2": [{"total": _cache_usage(210, 15)}],
        },
        stdout=[usage(100), None, usage(210)],
    )

    def amounts():
        row = _sqlite_implementer_correction(scheduler_paths, successor)
        return (
            _sqlite_implementer_correction(scheduler_paths, source).known_total_tokens,
            row.known_total_tokens,
            row.categories["cache_read"].known_total,
            _lineage_total(scheduler_paths, successor),
        )

    live = amounts()
    plain = _preview(scheduler_paths)
    recovered = _preview_rollouts(scheduler_paths)
    _publish_rollouts(scheduler_paths, recovered)
    assert live == amounts() == (0, 110, 10, 210)
    for preview in (plain, recovered):
        assert {a.stage: a.corrected.total_tokens for a in _implementer_rows(preview, source)} == {
            "initial": 100,
            "correction": 0,
        }
        (following,) = _implementer_rows(preview, successor)
        assert (following.corrected.total_tokens, following.corrected.cache_read) == (110, 10)


@pytest.mark.parametrize("historical", [True, False], ids=["hist", "selected"])
@pytest.mark.parametrize("scope", ["turn", "session", "session-no-cache"])
@pytest.mark.parametrize("reverse", [False, True])
def test_f07_known_base_direct_cache(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical, scope, reverse
):
    turn = scope == "turn"
    if turn:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    start = _cache_usage(100, 5) if scope == "session" else usage(100)
    notices = [{"total": usage(110), "last": last} for last in (_cache_usage(10, 3), usage(10))]
    source, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        steps={"0": [{"total": start}], "1": notices[::-1] if reverse else notices},
        stdout=[start, None, usage(100 if turn else 210)],
    )
    preview = _preview_rollouts(scheduler_paths)
    (failed,) = [row for row in _implementer_rows(preview, source) if row.stage == "correction"]
    _publish_rollouts(scheduler_paths, preview)
    row = _sqlite_implementer_correction(scheduler_paths, source)
    assert (row.known_total_tokens, row.categories["cache_read"].known_total) == (10, 3)
    assert (failed.corrected.total_tokens, failed.corrected.cache_read) == (10, 3)
    if not turn:
        assert failed.observed_cumulative.cache_read is None
    assert _run_implementer_amount(preview, successor) == 100
    assert _sqlite_implementer_correction(scheduler_paths, successor).known_total_tokens == 100
    assert _lineage_total(scheduler_paths, successor) == 210


@pytest.mark.parametrize("turn", [True, False], ids=["turn", "session"])
@pytest.mark.parametrize("conflict", [True, False], ids=["conflict", "smaller"])
def test_f07_known_base_rejects_unproven_cache(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, turn, conflict
):
    if turn:
        monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    end = 110 if conflict else 140
    increments = [_cache_usage(10, 3), _cache_usage(10, 4) if conflict else usage(10)]
    source, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=True,
        steps={"1": [{"total": usage(end), "last": last} for last in increments]},
        stdout=[usage(100), None, usage(210 - end if turn else 210)],
    )
    preview = _preview_rollouts(scheduler_paths)
    (failed,) = [row for row in _implementer_rows(preview, source) if row.stage == "correction"]
    expected = None if conflict else 40
    assert (failed.corrected.total_tokens, failed.corrected.cache_read) == (expected, None)
    assert _run_implementer_amount(preview, successor) == 210 - end
    _publish_rollouts(scheduler_paths, preview)
    row = _sqlite_implementer_correction(scheduler_paths, source)
    assert (row.known_total_tokens, row.categories["cache_read"].known_total) == (expected, None)
    assert _lineage_total(scheduler_paths, successor) == (200 if conflict else 210)


@pytest.mark.parametrize("historical", [True, False], ids=["hist", "selected"])
@pytest.mark.parametrize("reverse", [False, True], ids=["rich-first", "sparse-first"])
@pytest.mark.parametrize(
    ("stdout", "prefix", "end", "lineage"),
    [
        ((100, 10, 70), [], 140, 180),
        ((100, None, None, 30), [{"total": usage(170)}], 180, 140),
        (
            (100, 70, None, 30),
            [{"total": usage(n), "last": usage(10)} for n in (150, 170)],
            180,
            210,
        ),
    ],
    ids=["stdout", "gap", "rollback"],
)
def test_f07_turn_duplicate_cache_on_demonstrated_amount(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    historical,
    reverse,
    stdout,
    prefix,
    end,
    lineage,
):
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    notices = [{"total": usage(end), "last": last} for last in (_cache_usage(10, 3), usage(10))]
    if reverse:
        notices.reverse()
    *_, failed, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        steps={str(len(stdout) - 2): [*prefix, *notices]},
        stdout=[usage(n) if n is not None else None for n in stdout],
    )
    preview = _preview_rollouts(scheduler_paths)
    (row,) = [r for r in _implementer_rows(preview, failed) if r.stage == "correction"]
    assert preview.fit_to_publish
    assert (row.corrected.total_tokens, row.corrected.cache_read) == (10, 3)
    assert row.classification == ("partial" if prefix else "known")
    assert _run_implementer_amount(preview, successor) == stdout[-1]

    _publish_rollouts(scheduler_paths, preview)
    stored = _sqlite_implementer_correction(scheduler_paths, failed)
    assert (stored.known_total_tokens, stored.categories["cache_read"].known_total) == (10, 3)
    assert (
        _sqlite_implementer_correction(scheduler_paths, successor).known_total_tokens == stdout[-1]
    )
    assert _lineage_total(scheduler_paths, successor) == lineage
    assert stored.coverage == ("partial" if prefix else "complete")


@pytest.mark.parametrize("conflict", [False, True], ids=["sparse", "conflict"])
def test_f07_turn_stdout_smaller_than_session_jump(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, conflict
):
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    notices = [{"total": usage(140), "last": usage(10)}]
    if conflict:
        notices.append({"total": usage(140), "last": _cache_usage(10, 3)})
    source, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=True,
        steps={"1": notices},
        stdout=[usage(100), _cache_usage(10, 4) if conflict else usage(10), usage(70)],
    )
    preview = _preview_rollouts(scheduler_paths)
    (row,) = [r for r in _implementer_rows(preview, source) if r.stage == "correction"]
    if conflict:
        assert "codex_rollout_conflict" in row.diagnostics
        assert not preview.fit_to_publish
        return
    assert preview.fit_to_publish
    assert (row.corrected.total_tokens, row.corrected.cache_read) == (10, None)
    assert _run_implementer_amount(preview, successor) == 70
    _publish_rollouts(scheduler_paths, preview)
    assert _lineage_total(scheduler_paths, successor) == 180


@pytest.mark.parametrize("historical", [True, False], ids=["hist", "selected"])
@pytest.mark.parametrize("order", ["rich-first", "sparse-first", "no-last"])
@pytest.mark.parametrize("first", [110, 130])
@pytest.mark.parametrize("turn", [10, 40], ids=["conflict", "complete"])
def test_f07_turn_last_cannot_hide_local_span(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical, order, first, turn
):
    monkeypatch.setenv("FAKE_CODEX_PER_TURN", "1")
    notices = [{"total": usage(140), "last": last} for last in (_cache_usage(10, 3), usage(10))]
    if order == "no-last":
        notices = [{"total": usage(140)}]
    elif order == "sparse-first":
        notices.reverse()
    source, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        steps={"1": [{"total": usage(first), "last": usage(first - 100)}, *notices]},
        stdout=[usage(100), usage(turn), usage(70)],
    )
    preview = _preview_rollouts(scheduler_paths)
    (row,) = [r for r in _implementer_rows(preview, source) if r.stage == "correction"]
    if turn == 10:
        assert "codex_rollout_conflict" in row.diagnostics
        assert not preview.fit_to_publish
        return
    assert preview.fit_to_publish
    assert row.classification == "known"
    assert (row.corrected.total_tokens, row.corrected.cache_read) == (40, None)
    assert _run_implementer_amount(preview, successor) == 70
    _publish_rollouts(scheduler_paths, preview)
    stored = _sqlite_implementer_correction(scheduler_paths, source)
    assert (stored.known_total_tokens, stored.categories["cache_read"].known_total) == (40, None)
    assert _sqlite_implementer_correction(scheduler_paths, successor).known_total_tokens == 70
    assert _lineage_total(scheduler_paths, successor) == 210


@pytest.mark.parametrize("mode", ["live", "hist", "selected"])
@pytest.mark.parametrize("order", ["".join(p) for p in permutations("abc")])
@pytest.mark.parametrize(
    ("read", "write_count", "compatible"),
    [(22, None, False), (23, None, True), (60, 45, False), (60, 42, True)],
    ids=["22", "23", "joint-45", "joint-42"],
)
def test_f07_enriched_endpoint_rechecks_conflicting_increments(
    git_repo,
    scheduler_paths,
    fake_clis,
    monkeypatch,
    tmp_path,
    mode,
    order,
    read,
    write_count,
    compatible,
):
    start = _cache_usage(100, 20)
    end = _cache_usage(180, read)
    if write_count is None:
        first, second = _cache_usage(10, 3), usage(50)
    else:
        start["cache_write_input_tokens"] = 10
        end["cache_write_input_tokens"] = write_count
        first, second = _cache_usage(10, 1), dict(usage(10), cache_write_input_tokens=1)
    events = {
        "a": {"total": usage(180), "last": first},
        "b": {"total": usage(180), "last": second},
        "c": {"total": end, "last": usage(50)},
    }
    notices = [events[key] for key in order]
    live = mode == "live"
    *_, failed, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=mode == "hist",
        totals=[100, 180, 210] if live else None,
        steps={"0": [{"total": start}], "1" if live else "2": notices},
        stdout=[start, None, usage(210)] if live else [start, None, None, usage(210)],
    )

    def stored():
        return (
            _sqlite_implementer_correction(scheduler_paths, failed).known_total_tokens,
            _sqlite_implementer_correction(scheduler_paths, successor).known_total_tokens,
            _lineage_total(scheduler_paths, successor),
        )

    def amounts(preview):
        (row,) = [r for r in _implementer_rows(preview, failed) if r.stage == "correction"]
        return row.corrected.total_tokens, _run_implementer_amount(preview, successor)

    if live:
        initial = stored()
        plain = _preview(scheduler_paths)
        assert plain.fit_to_publish
    recovered = _preview_rollouts(scheduler_paths)
    assert recovered.fit_to_publish
    _publish_rollouts(scheduler_paths, recovered)
    if live:
        expected = (80, 30, 210) if compatible else (None, None, 100)
        assert initial == expected
        assert amounts(plain) == expected[:2]
        assert sum(n for n in _implementer_amounts(plain) if n is not None) == expected[2]
    expected = (None, 30, 130) if compatible else (None, None, 100)
    assert amounts(recovered) == expected[:2]
    assert stored() == expected


@pytest.mark.parametrize("historical", [True, False], ids=["hist", "selected"])
@pytest.mark.parametrize("conflict", [False, True], ids=["no-last", "conflict"])
@pytest.mark.parametrize("gap", ["foreign", "global"])
def test_f03_foreign_close_below_floor(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, historical, conflict, gap
):
    monkeypatch.setenv("FOREIGN_MODEL", "1")
    # Put the optional global advance after the foreign close at 130.
    # Directly after the counterless task it invalidates the 170 baseline.
    close = 150
    if gap == "global":
        monkeypatch.setenv("QUOTA_OPTIONAL", json.dumps([usage(140)]))
        close = 160
    notices = (
        [{"total": usage(close), "last": usage(n)} for n in (10, 20)]
        if conflict
        else [{"total": usage(close)}]
    )
    source, failed, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        historical=historical,
        totals=[100, 125, 140, 210],
        stdout=[usage(100), usage(170), None, usage(210)],
        steps={"2": notices},
    )
    preview = _preview_rollouts(scheduler_paths)
    assert preview.fit_to_publish
    _publish_rollouts(scheduler_paths, preview)
    assert {r.stage: r.corrected.total_tokens for r in _implementer_rows(preview, source)} == {
        "initial": 100,
        "correction": 70,
    }
    assert _sqlite_implementer_initial(scheduler_paths, source).known_total_tokens == 100
    assert _sqlite_implementer_correction(scheduler_paths, source).known_total_tokens == 70
    assert (
        _run_implementer_amount(preview, failed),
        _run_implementer_amount(preview, successor),
        _sqlite_implementer_correction(scheduler_paths, failed).known_total_tokens,
        _sqlite_implementer_correction(scheduler_paths, successor).known_total_tokens,
        _lineage_total(scheduler_paths, successor),
    ) == (None, None, None, None, 170)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("delta", [10, 40])
def test_f04_live_direct_cache(
    git_repo, scheduler_paths, fake_clis, monkeypatch, tmp_path, reverse, delta
):
    notices = [
        {"total": _cache_usage(100 + delta, 8), "last": last}
        for last in (_cache_usage(10, 3), usage(10))
    ]
    source, successor = _run_local_steps(
        git_repo,
        scheduler_paths,
        fake_clis,
        monkeypatch,
        tmp_path,
        steps={"1": notices[::-1] if reverse else notices},
        stdout=[usage(100), None, usage(210)],
    )

    def stored():
        row = _sqlite_implementer_correction(scheduler_paths, source)
        return row.known_total_tokens, row.categories["cache_read"].known_total

    initial = stored()
    plain = _preview(scheduler_paths)
    recovered = _preview_rollouts(scheduler_paths)
    _publish_rollouts(scheduler_paths, recovered)
    expected = (delta, 3 if delta == 10 else None)
    results = [initial]
    for preview in (plain, recovered):
        (failed,) = [row for row in _implementer_rows(preview, source) if row.stage == "correction"]
        results.append((failed.corrected.total_tokens, failed.corrected.cache_read))
        assert _run_implementer_amount(preview, successor) == 110 - delta
    results.append(stored())
    assert results == [expected] * 4
    assert _lineage_total(scheduler_paths, successor) == 210
