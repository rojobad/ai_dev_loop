"""P-01..04 historical usage publication, resume, and revert."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal, cast

import pytest
from tests.integration.test_phase25_3_sdk_recovery import _submit_sdk_run, _tick_until_kind
from tests.integration.test_phase30_1_usage_ingestion import _complete_codex
from tests.integration.test_phase30_1_usage_ingestion import scheduler_paths as scheduler_paths
from tests.integration.test_phase30_3_database_only_restore import (
    _drive_until_blocked,
    _run_sequence,
)
from tests.integration.test_phase31_3_preview import _checkpoint, _preview
from tests.unit.scheduler.test_phase27_2_codex_implementer import _run_until, _submit, _tick
from typer.testing import CliRunner

from ai_dev_loop.cli import app
from ai_dev_loop.dashboard.adapters.token_usage_read import token_usage_queries
from ai_dev_loop.dashboard.application.ports import DashboardReadError
from ai_dev_loop.dashboard.domain.filters import DashboardFilters
from ai_dev_loop.dashboard.domain.token_analytics import flow_leaves
from ai_dev_loop.errors import ValidationError
from ai_dev_loop.integration_api.run_service import IntegrationRunReadService
from ai_dev_loop.scheduler.application import usage_publication
from ai_dev_loop.scheduler.application.contracts import SchedulerEngineError
from ai_dev_loop.scheduler.application.implementer_timeout_retry import ImplementerRetryService
from ai_dev_loop.scheduler.application.start import start_run
from ai_dev_loop.scheduler.application.token_usage_query import (
    scheduler_sequence_usage,
    scheduler_usage,
)
from ai_dev_loop.scheduler.application.usage_ingestion import (
    _merge_observation,
    _ObservationWrite,
)
from ai_dev_loop.scheduler.application.usage_publication import UsageRecalculateBarrier
from ai_dev_loop.scheduler.application.usage_recalculate import (
    parse_usage_recalculate_request,
    run_usage_recalculate,
)
from ai_dev_loop.scheduler.domain.token_usage import (
    PublishedUsageContribution,
    normalize_cursor_usage,
)
from ai_dev_loop.scheduler.domain.usage_facts import UsageObservationCountersV1
from ai_dev_loop.scheduler.infrastructure import usage_publication as publication_store
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

_RUNNER = CliRunner()
_CUMULATIVE = (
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
)


def _lineage_total(paths: dict[str, Path], run_id: str) -> int | None:
    return scheduler_usage(run_id, **paths).recovery_lineage.known_total_tokens


def _build_historical_example(
    git_repo, scheduler_paths, monkeypatch, *, prompt: str | None = None
) -> str:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "delta.txt")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail_after_usage,success")
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps(list(_CUMULATIVE)),
    )
    source = _submit(git_repo, scheduler_paths, prompt=prompt)
    start_run(source, db_path=scheduler_paths["db_path"])
    tick = _tick(git_repo, scheduler_paths)
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    retry = ImplementerRetryService(
        tick.store, tick.artifacts, now_factory=lambda: datetime(2026, 10, 14, 12, tzinfo=UTC)
    ).retry(source, force=True)
    successor = retry.run_id
    _run_until(tick, successor, "completed", limit=160)
    _checkpoint(scheduler_paths["db_path"])
    _make_historical(scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    return successor


def _make_historical(database: Path) -> None:
    with sqlite3.connect(database) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO scheduler_codex_usage_legacy(attempt_id)
            SELECT attempt_id FROM scheduler_attempts
            WHERE component IN ('codex', 'codex_implementer')
            """
        )
        conn.execute(
            """
            DELETE FROM scheduler_codex_usage_active
            WHERE attempt_id IN (SELECT attempt_id FROM scheduler_codex_usage_legacy)
            """
        )
        conn.commit()


def _preview_digest(paths: dict[str, Path]) -> str:
    return _preview(paths, batch_size=100, max_attempts=100000).proposal_digest


def _apply(paths: dict[str, Path], digest: str, **overrides: object):
    request = parse_usage_recalculate_request(
        all_runs=True,
        check=False,
        apply=True,
        expected_digest=digest,
        batch_size=int(overrides.get("batch_size", 32)),
        max_attempts=int(overrides.get("max_attempts", 100000)),
    )
    return run_usage_recalculate(
        request,
        db_path=paths["db_path"],
        artifact_root=paths["artifact_root"],
        barrier=overrides.get("barrier"),  # type: ignore[arg-type]
    )


def test_p01_rejects_bad_modes_digest_and_missing_job(isolated_xdg: Path) -> None:
    db = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    cases = (
        ["scheduler", "usage-recalculate", "--all", "--apply"],
        ["scheduler", "usage-recalculate", "--all", "--apply", "--expected-digest", "zz"],
        ["scheduler", "usage-recalculate", "--all", "--check", "--apply"],
        ["scheduler", "usage-recalculate", "--resume", "not-a-job"],
        ["scheduler", "usage-recalculate", "--revert", "historical"],
        [
            "scheduler",
            "usage-recalculate",
            "--all",
            "--apply",
            "--expected-digest",
            "ab" * 32,
            "--batch-size",
            "0",
        ],
    )
    expected = {
        ("scheduler", "usage-recalculate", "--all", "--apply"): 4,
        ("scheduler", "usage-recalculate", "--all", "--apply", "--expected-digest", "zz"): 4,
        ("scheduler", "usage-recalculate", "--all", "--check", "--apply"): 4,
        ("scheduler", "usage-recalculate", "--resume", "not-a-job"): 4,
        ("scheduler", "usage-recalculate", "--revert", "historical"): 4,
        (
            "scheduler",
            "usage-recalculate",
            "--all",
            "--apply",
            "--expected-digest",
            "ab" * 32,
            "--batch-size",
            "0",
        ): 4,
    }
    for args in cases:
        result = _RUNNER.invoke(app, args)
        assert result.exit_code == expected[tuple(args)], (args, result.exit_code, result.stderr)
        assert not db.exists()
    with pytest.raises(ValidationError):
        parse_usage_recalculate_request(all_runs=True, check=True, apply=True)


def test_p01_p03_publish_historical_470_to_210(git_repo, scheduler_paths, monkeypatch) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    before = _lineage_total(scheduler_paths, successor)
    preview = _preview(scheduler_paths, batch_size=100)
    assert preview.fit_to_publish is True
    assert preview.summary.original_known_total == 470
    assert preview.summary.corrected_known_total == 210
    if before != 470:
        pytest.fail(f"historical public lineage was {before}, expected 470")
    receipt = _apply(scheduler_paths, preview.proposal_digest)
    assert receipt.published is True
    assert receipt.job_status == "completed"
    assert _lineage_total(scheduler_paths, successor) == 210
    repeated = _apply(scheduler_paths, preview.proposal_digest)
    assert repeated.revision_id == receipt.revision_id
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
        facts = conn.execute("SELECT COUNT(*) FROM scheduler_usage_attempt_facts").fetchone()[0]
    assert versions == 1
    assert facts >= 3
    text = _RUNNER.invoke(
        app,
        [
            "scheduler",
            "usage-recalculate",
            "--all",
            "--apply",
            "--expected-digest",
            preview.proposal_digest,
            "--output",
            "json",
        ],
    )
    assert text.exit_code == 0, text.stderr
    payload = json.loads(text.stdout)
    assert payload["published"] is True
    assert payload["corrected_known_total"] == 210


def test_p01_wrong_digest_and_active_inventory_refuse_apply(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    with pytest.raises(SchedulerEngineError, match="digest"):
        _apply(scheduler_paths, "ab" * 32)
    assert _lineage_total(scheduler_paths, successor) == 470
    del preview


def test_p01_active_inventory_refuses_apply(git_repo, scheduler_paths, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "active.txt")
    run_id = _submit(git_repo, scheduler_paths)
    start_run(run_id, db_path=scheduler_paths["db_path"])
    from ai_dev_loop.scheduler.application.fake_attempt_backend import (
        FakeAgentProcessBackend,
        FakeAttemptScenario,
    )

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
    blocked = _preview(scheduler_paths)
    assert blocked.summary.active >= 1
    assert blocked.fit_to_publish is False
    with pytest.raises(SchedulerEngineError):
        _apply(scheduler_paths, blocked.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert active is None


def test_p02_resume_interrupt_and_writer_competition(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="before_batch_commit"):
        _apply(scheduler_paths, digest, batch_size=1, barrier="before_batch_commit")
    assert _lineage_total(scheduler_paths, successor) == 470
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_recalculate_items WHERE status='pending'"
        ).fetchone()[0]
        public = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert pending >= 1
    assert public is None
    with pytest.raises(SchedulerEngineError, match="bounds"):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                resume_job_id=job_id,
                batch_size=2,
                max_attempts=100000,
            ),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
    holder = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        with sqlite3.connect(scheduler_paths["db_path"]) as conn:
            conn.execute(
                "UPDATE scheduler_usage_recalculate_jobs SET writer_pid = ?, status='running'",
                (holder.pid,),
            )
            conn.commit()
        with pytest.raises(SchedulerEngineError, match="writer"):
            run_usage_recalculate(
                parse_usage_recalculate_request(
                    all_runs=False,
                    check=False,
                    resume_job_id=job_id,
                    batch_size=1,
                    max_attempts=100000,
                ),
                db_path=scheduler_paths["db_path"],
                artifact_root=scheduler_paths["artifact_root"],
            )
    finally:
        holder.kill()
        holder.wait(timeout=10)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_recalculate_jobs SET writer_pid = ?",
            (999999,),
        )
        conn.commit()
    resumed = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id=job_id,
            batch_size=1,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert resumed.published is True
    assert _lineage_total(scheduler_paths, successor) == 210


def test_p03_stale_publication_and_crash_after_activate(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            """
            UPDATE scheduler_usage_observations
            SET payload_sha256 = ?
            WHERE role = 'implementer'
            """,
            ("ab" * 32,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError):
        _apply(scheduler_paths, digest)
    try:
        stale_total = _lineage_total(scheduler_paths, successor)
    except Exception:
        stale_total = None
    assert stale_total in {470, None}


def test_p03_crash_after_activate_retries_once(git_repo, scheduler_paths, monkeypatch) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_activate_before_receipt"):
        _apply(scheduler_paths, digest, barrier="after_activate_before_receipt")
    assert _lineage_total(scheduler_paths, successor) == 210
    retry = _apply(scheduler_paths, digest)
    assert retry.published is True
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
    assert versions == 1


def test_p04_revert_repeat_reapply_and_dependent_block(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    authority = _authority_digest(scheduler_paths["db_path"])
    artifacts = _artifact_digest(scheduler_paths["artifact_root"])
    published = _apply(scheduler_paths, preview.proposal_digest)
    assert published.revision_id is not None
    assert _authority_digest(scheduler_paths["db_path"]) == authority
    assert _artifact_digest(scheduler_paths["artifact_root"]) == artifacts
    reverted = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            revert=published.revision_id,
            expected_digest=preview.proposal_digest,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert reverted.published is False
    assert _lineage_total(scheduler_paths, successor) == 470
    assert _authority_digest(scheduler_paths["db_path"]) == authority
    assert _artifact_digest(scheduler_paths["artifact_root"]) == artifacts
    with pytest.raises(SchedulerEngineError, match="obsolete|no active"):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                revert=published.revision_id,
                expected_digest=preview.proposal_digest,
            ),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
    republished = _apply(scheduler_paths, _preview_digest(scheduler_paths))
    assert _lineage_total(scheduler_paths, successor) == 210
    independent = _submit(git_repo, scheduler_paths, prompt="later independent")
    start_run(independent, db_path=scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        before_runs = conn.execute("SELECT COUNT(*) FROM scheduler_runs").fetchone()[0]
        reservations = conn.execute(
            "SELECT COUNT(*) FROM scheduler_repository_reservations"
        ).fetchone()[0]
    reverted_again = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            revert=republished.revision_id,
            expected_digest=republished.proposal_digest,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert reverted_again.published is False
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        assert conn.execute("SELECT COUNT(*) FROM scheduler_runs").fetchone()[0] == before_runs
        assert (
            conn.execute("SELECT COUNT(*) FROM scheduler_repository_reservations").fetchone()[0]
            == reservations
        )
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
    assert versions >= 1
    published_final = _apply(scheduler_paths, _preview_digest(scheduler_paths))
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        session = conn.execute(
            "SELECT session_key FROM scheduler_codex_usage_identities LIMIT 1"
        ).fetchone()
        if session is not None:
            conn.execute(
                """
                INSERT INTO scheduler_codex_usage_identities(attempt_id, session_key)
                VALUES ('later-dependent-attempt', ?)
                """,
                (str(session[0]),),
            )
            conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="dependent"):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                revert=published_final.revision_id,
                expected_digest=published_final.proposal_digest,
            ),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
    assert _lineage_total(scheduler_paths, successor) == 210


def test_p02_interrupt_after_commit_and_between_attempts(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="between_attempts"):
        _apply(scheduler_paths, digest, batch_size=2, barrier="between_attempts")
    assert _lineage_total(scheduler_paths, successor) == 470
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        public = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        candidates = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_recalculate_items WHERE status='candidate'"
        ).fetchone()[0]
    assert public is None
    assert candidates == 0
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                resume_job_id=job_id,
                batch_size=2,
                max_attempts=100000,
            ),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
            barrier="after_batch_commit",
        )
    assert _lineage_total(scheduler_paths, successor) == 470
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        public = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        candidates = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_recalculate_items WHERE status='candidate'"
        ).fetchone()[0]
    assert public is None
    assert candidates >= 1
    resumed = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id=job_id,
            batch_size=2,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert resumed.published is True
    assert _lineage_total(scheduler_paths, successor) == 210


def test_p01_check_on_schema_23_does_not_migrate(isolated_xdg: Path) -> None:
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
        conn.execute("DELETE FROM scheduler_schema_migrations WHERE version >= 24")
        conn.execute("PRAGMA user_version = 23")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = database.read_bytes()
    receipt = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=database,
        artifact_root=isolated_xdg / "unused-artifacts",
    )
    assert receipt.base_schema_version == 23
    assert database.read_bytes() == before
    with sqlite3.connect(database) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        names = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master")}
    assert version == 23
    assert "scheduler_usage_publication_active" not in names


_CURSOR_VECTOR = {
    "input_tokens": 10,
    "output_tokens": 6,
    "cache_read_tokens": 4,
    "cache_write_tokens": 3,
    "total_tokens": 23,
    "reasoning_tokens": 2,
}
_CURSOR_UNKNOWN_REASONING = {
    "input_tokens": 10,
    "output_tokens": 6,
    "cache_read_tokens": 4,
    "cache_write_tokens": 3,
    "total_tokens": 23,
}
_REVIEW_VECTOR = {
    "input_tokens": 25,
    "cached_input_tokens": 5,
    "output_tokens": 5,
    "reasoning_output_tokens": 3,
    "total_tokens": 30,
}


def _artifact_digest(root: Path) -> str:
    digest = hashlib.sha256()
    if not root.exists():
        return digest.hexdigest()
    for path in sorted(item for item in root.rglob("*") if item.is_file()):
        digest.update(str(path.relative_to(root)).encode())
        digest.update(path.read_bytes())
    return digest.hexdigest()


def _authority_digest(database: Path) -> str:
    with sqlite3.connect(database) as conn:
        payload = {
            "runs": conn.execute("SELECT run_id, state_payload FROM scheduler_runs").fetchall(),
            "attempts": conn.execute(
                "SELECT attempt_id, status FROM scheduler_attempts"
            ).fetchall(),
            "reservations": conn.execute(
                "SELECT worktree_key, run_id, status FROM scheduler_repository_reservations"
            ).fetchall(),
            "facts": conn.execute(
                "SELECT logical_attempt_id, fact_payload, payload_sha256 FROM scheduler_usage_attempt_facts"
            ).fetchall(),
            "observations": conn.execute(
                """
                SELECT observation_id, native_payload, normalized_payload, payload_sha256
                FROM scheduler_usage_observations
                """
            ).fetchall(),
            "events": conn.execute(
                "SELECT event_id, run_id, event_kind, event_payload FROM scheduler_events"
            ).fetchall(),
            "effects": conn.execute(
                "SELECT dispatch_id, effect_kind, status FROM scheduler_effects"
            ).fetchall(),
        }
    return hashlib.sha256(json.dumps(payload, default=str, sort_keys=True).encode()).hexdigest()


def _dashboard_total(
    paths: dict[str, Path], run_id: str
) -> tuple[int | None, str, tuple[object, ...]]:
    with sqlite3.connect(paths["db_path"]) as conn:
        start = conn.execute(
            """
            SELECT MIN(launch_requested_at) FROM scheduler_attempts
            WHERE launch_requested_at IS NOT NULL
            """
        ).fetchone()[0]
    moment = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
    filters = DashboardFilters.parse(
        from_value=(moment - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        to_value=(moment + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        time_zone="UTC",
    )
    result = token_usage_queries(
        db_path=paths["db_path"], artifact_root=paths["artifact_root"]
    ).query(filters, run_id)
    return result.source.known_total_tokens, result.source.coverage, result.rows


def _build_mixed_vector(
    git_repo,
    isolated_xdg,
    fake_clis,
    monkeypatch,
    tmp_path,
    *,
    cursor_usage: dict[str, object] | None = None,
) -> tuple[str, dict[str, Path]]:
    fake_clis["codex_models_file"].write_text(
        json.dumps(
            {
                "models": [
                    {"id": "gpt-5.5", "supported_reasoning_efforts": ["xhigh"]},
                    {"id": "gpt-5.6-sol", "supported_reasoning_efforts": ["high"]},
                    {"id": "gpt-6.1-sol", "supported_reasoning_efforts": ["high"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv("FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON", json.dumps([_REVIEW_VECTOR]))
    monkeypatch.setenv(
        "FAKE_CURSOR_SDK_USAGE_JSON",
        json.dumps(_CURSOR_VECTOR if cursor_usage is None else cursor_usage),
    )
    run_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo,
        isolated_xdg,
        monkeypatch,
        tmp_path,
        short_name="Mixed publication",
    )
    _tick_until_kind(tick, store, run_id, "completed", "completed_with_residual_risk")
    _checkpoint(db)
    return run_id, {"db_path": db, "artifact_root": artifacts}


def test_f01_mixed_provider_vector_preserves_counters_and_coverage(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_id, paths = _build_mixed_vector(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path)
    preview = _preview(paths, batch_size=100)
    assert preview.fit_to_publish is True
    receipt = _apply(paths, preview.proposal_digest)
    assert receipt.published is True
    report = scheduler_usage(run_id, **paths)
    assert report.direct.known_total_tokens == 53
    assert report.direct.coverage == "complete"
    assert report.recovery_lineage.known_total_tokens == 53
    cursor = next(item for item in report.direct.breakdowns if item.provider == "cursor")
    review = next(item for item in report.direct.breakdowns if item.provider == "codex")
    assert cursor.native_categories["input_tokens"].known_total == 10
    assert cursor.categories["cache_read"].known_total == 4
    assert cursor.categories["cache_write"].known_total == 3
    assert cursor.categories["input_total"].known_total == 17
    assert cursor.categories["reasoning_output"].known_total == 2
    assert review.categories["reasoning_output"].known_total == 3
    inspect = IntegrationRunReadService(
        SqliteSchedulerStore.open_readonly(paths["db_path"]),
        artifact_root=paths["artifact_root"],
    ).inspect_run(run_id)
    assert inspect.token_usage is not None
    assert inspect.token_usage.direct.known_total_tokens == 53
    total, coverage, rows = _dashboard_total(paths, run_id)
    assert total == 53
    assert coverage == "complete"
    with sqlite3.connect(paths["db_path"]) as conn:
        conn.row_factory = sqlite3.Row
        items = conn.execute(
            "SELECT contribution_payload, provider FROM scheduler_usage_publication_items"
        ).fetchall()
    leaves = 0
    for row in items:
        if row["contribution_payload"] is None:
            continue
        contribution = PublishedUsageContribution.model_validate_json(row["contribution_payload"])
        parts = flow_leaves(contribution.provider, contribution.normalized)
        assert parts is not None
        leaves += sum(value for _name, value in parts)
        if contribution.provider == "cursor":
            assert contribution.native.input_tokens == 10
            assert contribution.normalized.input_uncached == 10
            assert contribution.normalized.input_total == 17
            assert contribution.normalized.reasoning_output == 2
    assert leaves == 53
    del rows


def test_f02_completed_resume_after_revert_does_not_republish(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    published = _apply(scheduler_paths, preview.proposal_digest)
    assert published.job_id is not None
    run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            revert=published.revision_id,
            expected_digest=preview.proposal_digest,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert _lineage_total(scheduler_paths, successor) == 470
    resumed = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id=published.job_id,
            batch_size=32,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert resumed.published is False
    assert "withdrawn" in resumed.diagnostics
    assert _lineage_total(scheduler_paths, successor) == 470
    fresh = _preview(scheduler_paths, batch_size=100)
    republished = _apply(scheduler_paths, fresh.proposal_digest)
    assert republished.published is True
    assert _lineage_total(scheduler_paths, successor) == 210
    first = republished.revision_id
    rolled = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            revert=first,
            expected_digest=fresh.proposal_digest,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert rolled.published is False
    assert _lineage_total(scheduler_paths, successor) == 470


def test_f03_receipts_are_distinct_across_publish_and_revert_cycles(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    first = _apply(scheduler_paths, preview.proposal_digest)
    run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            revert=first.revision_id,
            expected_digest=preview.proposal_digest,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    second_preview = _preview(scheduler_paths, batch_size=100)
    second = _apply(scheduler_paths, second_preview.proposal_digest)
    run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            revert=second.revision_id,
            expected_digest=second_preview.proposal_digest,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        rows = conn.execute(
            """
            SELECT receipt_id, action, revision_id, previous_revision_id
            FROM scheduler_usage_publication_receipts
            ORDER BY created_at, receipt_id
            """
        ).fetchall()
    assert len(rows) == 4
    assert len({row[0] for row in rows}) == 4
    assert [row[1] for row in rows] == ["publish", "revert", "publish", "revert"]


def test_f04_public_reads_fail_closed_on_tampered_publication(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    _apply(scheduler_paths, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            """
            UPDATE scheduler_usage_publication_items
            SET contribution_payload = ?
            WHERE contribution_payload IS NOT NULL
            """,
            ('{"provider":"codex"}',),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid"):
        scheduler_usage(successor, **scheduler_paths)
    inspect = IntegrationRunReadService(
        SqliteSchedulerStore.open_readonly(scheduler_paths["db_path"]),
        artifact_root=scheduler_paths["artifact_root"],
    )
    with pytest.raises(Exception, match="invalid|inconsistent|integrity"):
        inspect.inspect_run(successor)
    with pytest.raises(Exception, match="invalid|integrity"):
        _dashboard_total(scheduler_paths, successor)
    restored = scheduler_paths["db_path"].read_bytes()
    with pytest.raises(SchedulerEngineError, match="invalid"):
        scheduler_usage(
            successor,
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"].parent / "missing-artifacts",
        )
    assert scheduler_paths["db_path"].read_bytes() == restored
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute("DELETE FROM scheduler_usage_publication_items")
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid"):
        scheduler_usage(successor, **scheduler_paths)


def test_f05_rejected_apply_does_not_migrate_schema_23(isolated_xdg: Path) -> None:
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
        conn.execute("DELETE FROM scheduler_schema_migrations WHERE version >= 24")
        conn.execute("PRAGMA user_version = 23")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    before = database.read_bytes()
    missing = _RUNNER.invoke(
        app,
        ["scheduler", "usage-recalculate", "--resume", "ab" * 16, "--output", "json"],
    )
    assert missing.exit_code == 4
    apply = _RUNNER.invoke(
        app,
        [
            "scheduler",
            "usage-recalculate",
            "--all",
            "--apply",
            "--expected-digest",
            "ab" * 32,
            "--output",
            "json",
        ],
    )
    assert apply.exit_code == 4
    assert database.read_bytes() == before
    with sqlite3.connect(database) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 23
        names = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master")}
    assert "scheduler_usage_publication_active" not in names


def test_f05_wrong_digest_on_schema_24_leaves_authority_unchanged(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    before = scheduler_paths["db_path"].read_bytes()
    authority = _authority_digest(scheduler_paths["db_path"])
    result = _RUNNER.invoke(
        app,
        [
            "scheduler",
            "usage-recalculate",
            "--all",
            "--apply",
            "--expected-digest",
            "ab" * 32,
        ],
    )
    assert result.exit_code == 1
    assert scheduler_paths["db_path"].read_bytes() == before
    assert _authority_digest(scheduler_paths["db_path"]) == authority


def test_f06_same_process_writers_and_substituted_candidates(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        _apply(scheduler_paths, digest, batch_size=1, barrier="after_batch_commit")
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        conn.execute(
            "UPDATE scheduler_usage_recalculate_jobs SET writer_pid = ?, writer_token = ?, status='running'",
            (__import__("os").getpid(), "ab" * 16),
        )
        conn.commit()
    with pytest.raises(SchedulerEngineError, match="writer"):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                resume_job_id=job_id,
                batch_size=1,
                max_attempts=100000,
            ),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_recalculate_jobs SET writer_pid = NULL, writer_token = NULL, status='stopped'"
        )
        conn.execute(
            """
            UPDATE scheduler_usage_recalculate_items
            SET candidate_payload = '{"attempt_id":"substituted"}'
            WHERE status = 'candidate'
            """
        )
        conn.commit()
    with pytest.raises(SchedulerEngineError, match="candidate"):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                resume_job_id=job_id,
                batch_size=1,
                max_attempts=100000,
            ),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
    assert _lineage_total(scheduler_paths, successor) == 470


def test_f07_conflict_is_durable_after_source_restore(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        _apply(scheduler_paths, digest, batch_size=1, barrier="after_batch_commit")
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        original = conn.execute(
            "SELECT observation_id, payload_sha256 FROM scheduler_usage_observations"
        ).fetchall()
        conn.execute(
            "UPDATE scheduler_usage_observations SET payload_sha256 = ?",
            ("cd" * 32,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="proposal|source"):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                resume_job_id=job_id,
                batch_size=1,
                max_attempts=100000,
            ),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        status, codes, token = conn.execute(
            """
            SELECT status, diagnostic_codes, writer_token
            FROM scheduler_usage_recalculate_jobs WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        for observation_id, digest_value in original:
            conn.execute(
                "UPDATE scheduler_usage_observations SET payload_sha256 = ? WHERE observation_id = ?",
                (digest_value, observation_id),
            )
        conn.commit()
    assert status == "conflict"
    assert "proposal_changed" in codes or "source_changed" in codes
    assert token is None
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="proposal"):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                resume_job_id=job_id,
                batch_size=1,
                max_attempts=100000,
            ),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
    assert _lineage_total(scheduler_paths, successor) == 470


def test_f08_unrelated_later_codex_does_not_block_cursor_cut(
    git_repo, isolated_xdg, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    run_id, paths = _build_mixed_vector(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path)
    preview = _preview(paths, batch_size=100)
    published = _apply(paths, preview.proposal_digest)
    later_repo = tmp_path / "later-repo"
    later_repo.mkdir()
    subprocess.run(["git", "init"], cwd=later_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    from tests.conftest import FIXTURE_REPO

    for relative in (
        "ai_dev_loop.yaml",
        "docs/plans/sample-plan.md",
        "docs/plans/prompt_sample-plan.txt",
    ):
        destination = later_repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            (FIXTURE_REPO / relative).read_text(encoding="utf-8"), encoding="utf-8"
        )
    subprocess.run(["git", "add", "."], cwd=later_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "later fixture"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SESSION_ID", "019def00-0000-0000-0000-0000000000d1")
    monkeypatch.setenv("FAKE_CODEX_REVIEWER_SESSION_ID", "019def00-0000-0000-0000-0000000000d2")
    later, _state = _complete_codex(
        later_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=[
            {"input_tokens": 8, "cached_input_tokens": 0, "output_tokens": 2, "total_tokens": 10}
        ],
        review_usage=[{"input_tokens": 4, "cached_input_tokens": 0, "output_tokens": 1}],
    )
    later_total = scheduler_usage(later, **scheduler_paths).direct.known_total_tokens
    reverted = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            revert=published.revision_id,
            expected_digest=preview.proposal_digest,
        ),
        db_path=paths["db_path"],
        artifact_root=paths["artifact_root"],
    )
    assert reverted.published is False
    assert scheduler_usage(later, **scheduler_paths).direct.known_total_tokens == later_total
    assert scheduler_usage(run_id, **paths).direct.known_total_tokens == 53


def test_f09_publication_projects_model_and_not_applicable_without_facts(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_id, paths = _build_mixed_vector(git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path)
    preview = _preview(paths, batch_size=100)
    _apply(paths, preview.proposal_digest)
    with sqlite3.connect(paths["db_path"]) as conn:
        models = [
            row[0]
            for row in conn.execute(
                """
                SELECT configured_model FROM scheduler_usage_publication_items
                WHERE configured_model IS NOT NULL
                """
            )
        ]
        conn.execute("DELETE FROM scheduler_usage_observations")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts")
        conn.commit()
    _checkpoint(paths["db_path"])
    report = scheduler_usage(run_id, db_path=paths["db_path"], artifact_root=paths["artifact_root"])
    assert report.direct.known_total_tokens == 53
    assert report.direct.coverage == "complete"
    _total, _coverage, rows = _dashboard_total(
        {"db_path": paths["db_path"], "artifact_root": paths["artifact_root"]},
        run_id,
    )
    grouped = {row.configured_model for row in rows}
    assert "grok-4.7" in grouped
    assert "gpt-6.1-sol" in grouped
    assert set(models) <= grouped
    restored = paths["db_path"].read_bytes()
    again = scheduler_usage(
        run_id, db_path=paths["db_path"], artifact_root=tmp_path / "missing-artifacts"
    )
    assert again.direct.known_total_tokens == 53
    assert paths["db_path"].read_bytes() == restored


def test_f09_unsent_preflight_remains_not_applicable(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    fake_clis["codex_models_file"].write_text(
        json.dumps(
            {
                "models": [
                    {"id": "gpt-5.5", "supported_reasoning_efforts": ["xhigh"]},
                    {"id": "gpt-6.1-sol", "supported_reasoning_efforts": ["high"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv("FAKE_CURSOR_SDK_TURN_PREFLIGHT_FAILURE", "1")
    preflight_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Preflight publication"
    )
    _tick_until_kind(tick, store, preflight_id, "blocked")
    _checkpoint(db)
    preview = run_usage_recalculate(
        parse_usage_recalculate_request(all_runs=True, check=True),
        db_path=db,
        artifact_root=artifacts,
    )
    assert preview.fit_to_publish is True
    _apply({"db_path": db, "artifact_root": artifacts}, preview.proposal_digest)
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            """
            SELECT classification, coverage, contribution_payload
            FROM scheduler_usage_publication_items
            WHERE run_id = ? AND provider = 'cursor'
            """,
            (preflight_id,),
        ).fetchone()
        conn.execute("DELETE FROM scheduler_usage_observations")
        conn.execute("DELETE FROM scheduler_usage_attempt_facts")
        conn.commit()
    assert row is not None
    assert row[0] == "not_applicable"
    assert row[1] == "not_applicable"
    assert row[2] is None
    _checkpoint(db)
    report = scheduler_usage(preflight_id, db_path=db, artifact_root=artifacts)
    assert report.direct.coverage == "not_applicable"
    restored = scheduler_usage(
        preflight_id, db_path=db, artifact_root=tmp_path / "missing-preflight-artifacts"
    )
    assert restored.direct.coverage == "not_applicable"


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


def test_p03_concurrent_reader_sees_complete_revision(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    paused, release = _pause_barrier(monkeypatch, "before_activate")
    seen: list[int | None] = []
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _apply(scheduler_paths, digest)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=writer)
    worker.start()
    assert paused.wait(timeout=30)
    seen.append(_lineage_total(scheduler_paths, successor))
    release.set()
    worker.join(timeout=30)
    seen.append(_lineage_total(scheduler_paths, successor))
    assert errors == []
    assert seen == [470, 210]


def test_p03_activation_rejects_concurrent_observation_change(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    paused, release = _pause_barrier(monkeypatch, "before_activate")
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _apply(scheduler_paths, digest)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=writer)
    worker.start()
    assert paused.wait(timeout=30)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_observations SET payload_sha256 = ?",
            ("ef" * 32,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    release.set()
    worker.join(timeout=30)
    assert errors
    assert isinstance(errors[0], SchedulerEngineError)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        public = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        status = conn.execute("SELECT status FROM scheduler_usage_recalculate_jobs").fetchone()[0]
    assert public is None
    assert status == "conflict"
    try:
        stale_total = _lineage_total(scheduler_paths, successor)
    except Exception:
        stale_total = None
    assert stale_total in {470, None}


def test_p02_same_process_writer_blocks_until_release(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    paused, release = _pause_barrier(monkeypatch, "after_batch_commit")
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _apply(scheduler_paths, digest, batch_size=1)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=writer)
    worker.start()
    assert paused.wait(timeout=30)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
    with pytest.raises(SchedulerEngineError, match="writer"):
        run_usage_recalculate(
            parse_usage_recalculate_request(
                all_runs=False,
                check=False,
                resume_job_id=job_id,
                batch_size=1,
                max_attempts=100000,
            ),
            db_path=scheduler_paths["db_path"],
            artifact_root=scheduler_paths["artifact_root"],
        )
    assert _lineage_total(scheduler_paths, successor) == 470
    release.set()
    worker.join(timeout=60)
    assert errors == []
    assert _lineage_total(scheduler_paths, successor) == 210


def test_p05_sequence_publication_survives_sqlite_restore(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "delta.txt")
    sequence_id, phase_ids = _run_sequence(git_repo, scheduler_paths)
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview(scheduler_paths, batch_size=100)
    assert preview.fit_to_publish is True
    before = scheduler_sequence_usage(sequence_id, **scheduler_paths)
    receipt = _apply(scheduler_paths, preview.proposal_digest)
    assert receipt.published is True
    published = scheduler_sequence_usage(sequence_id, **scheduler_paths)
    restored = tmp_path / "sequence-restore"
    restored.mkdir()
    backup = restored / "engine.sqlite3"
    with sqlite3.connect(scheduler_paths["db_path"]) as source:
        source.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        target = sqlite3.connect(backup)
        try:
            source.backup(target)
        finally:
            target.close()
    before_bytes = backup.read_bytes()
    again = scheduler_sequence_usage(
        sequence_id,
        db_path=backup,
        artifact_root=restored / "missing-artifacts",
    )
    assert again.sequence.known_total_tokens == published.sequence.known_total_tokens
    assert again.sequence.coverage == published.sequence.coverage
    assert backup.read_bytes() == before_bytes
    inspect = IntegrationRunReadService(
        SqliteSchedulerStore.open_readonly(backup),
        artifact_root=restored / "missing-artifacts",
    ).inspect_run(phase_ids[0])
    assert inspect.token_usage is not None
    total, coverage, _rows = _dashboard_total(
        {"db_path": backup, "artifact_root": restored / "missing-artifacts"},
        phase_ids[0],
    )
    assert coverage == inspect.token_usage.direct.coverage
    del before, total


def _revert(paths: dict[str, Path], revision_id: str | None, digest: str):
    return run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            revert=revision_id,
            expected_digest=digest,
        ),
        db_path=paths["db_path"],
        artifact_root=paths["artifact_root"],
    )


def _resume(paths: dict[str, Path], job_id: str, **overrides: object):
    return run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id=job_id,
            batch_size=int(overrides.get("batch_size", 32)),
            max_attempts=int(overrides.get("max_attempts", 100000)),
        ),
        db_path=paths["db_path"],
        artifact_root=Path(str(overrides.get("artifact_root", paths["artifact_root"]))),
    )


def test_f02_old_digest_cannot_republish_after_revert(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    published = _apply(scheduler_paths, preview.proposal_digest)
    _revert(scheduler_paths, published.revision_id, preview.proposal_digest)
    assert _lineage_total(scheduler_paths, successor) == 470
    reused = _apply(scheduler_paths, preview.proposal_digest)
    assert reused.published is False
    assert "withdrawn" in reused.diagnostics
    assert reused.corrected_known_total == published.corrected_known_total
    assert _lineage_total(scheduler_paths, successor) == 470
    fresh = _preview(scheduler_paths, batch_size=100)
    assert fresh.proposal_digest != preview.proposal_digest
    republished = _apply(scheduler_paths, fresh.proposal_digest)
    assert republished.published is True
    with pytest.raises(SchedulerEngineError, match="obsolete"):
        _revert(scheduler_paths, published.revision_id, preview.proposal_digest)
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f02_competing_applies_and_distinct_revision_rollback(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    paused, release = _pause_barrier(monkeypatch, "before_job_create")
    errors: list[BaseException] = []

    def first() -> None:
        try:
            _apply(scheduler_paths, digest)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=first)
    worker.start()
    assert paused.wait(timeout=30)
    winner = _apply(scheduler_paths, digest)
    assert winner.published is True
    assert _lineage_total(scheduler_paths, successor) == 210
    release.set()
    worker.join(timeout=30)
    assert errors
    assert _lineage_total(scheduler_paths, successor) == 210
    first_revision = winner.revision_id
    _revert(scheduler_paths, first_revision, digest)
    second_preview = _preview(scheduler_paths, batch_size=100)
    second = _apply(scheduler_paths, second_preview.proposal_digest)
    later = _submit(git_repo, scheduler_paths, prompt="distinct later inventory")
    start_run(later, db_path=scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    third_preview = _preview(scheduler_paths, batch_size=100)
    if third_preview.fit_to_publish and third_preview.proposal_digest != second.proposal_digest:
        third = _apply(scheduler_paths, third_preview.proposal_digest)
        rolled = _revert(scheduler_paths, third.revision_id, third.proposal_digest)
        assert rolled.revision_id == second.revision_id
        assert _lineage_total(scheduler_paths, successor) == 210
    else:
        rolled = _revert(scheduler_paths, second.revision_id, second.proposal_digest)
        assert rolled.published is False
        assert _lineage_total(scheduler_paths, successor) == 470


def test_f04_replaced_contribution_and_damaged_rollback_destination(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    first = _apply(scheduler_paths, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        rows = conn.execute(
            """
            SELECT attempt_id, contribution_payload
            FROM scheduler_usage_publication_items
            WHERE contribution_payload IS NOT NULL
            """
        ).fetchall()
        parsed = [
            (attempt_id, PublishedUsageContribution.model_validate_json(payload), payload)
            for attempt_id, payload in rows
        ]
        fifty = next(item for item in parsed if item[1].normalized.total_tokens == 50)
        hundred = next(item for item in parsed if item[1].normalized.total_tokens == 100)
        conn.execute(
            """
            UPDATE scheduler_usage_publication_items
            SET contribution_payload = ?
            WHERE attempt_id = ?
            """,
            (hundred[2], fifty[0]),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid"):
        scheduler_usage(successor, **scheduler_paths)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            """
            UPDATE scheduler_usage_publication_items
            SET contribution_payload = ?
            WHERE attempt_id = ?
            """,
            (fifty[2], fifty[0]),
        )
        models = conn.execute(
            """
            SELECT attempt_id, role, stage
            FROM scheduler_usage_publication_items
            WHERE inference = 1
            ORDER BY attempt_id
            """
        ).fetchall()
        implementer = next(row for row in models if row[1] == "implementer")
        reviewer = next(row for row in models if row[1] == "reviewer")
        conn.execute(
            "UPDATE scheduler_usage_publication_items SET role = ?, stage = ? WHERE attempt_id = ?",
            (reviewer[1], reviewer[2], implementer[0]),
        )
        conn.execute(
            "UPDATE scheduler_usage_publication_items SET role = ?, stage = ? WHERE attempt_id = ?",
            (implementer[1], implementer[2], reviewer[0]),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid"):
        scheduler_usage(successor, **scheduler_paths)
    inspect = IntegrationRunReadService(
        SqliteSchedulerStore.open_readonly(scheduler_paths["db_path"]),
        artifact_root=scheduler_paths["artifact_root"],
    )
    with pytest.raises(Exception, match="invalid|inconsistent|integrity"):
        inspect.inspect_run(successor)
    with pytest.raises(Exception, match="invalid|integrity"):
        _dashboard_total(scheduler_paths, successor)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_publication_items SET role = ?, stage = ? WHERE attempt_id = ?",
            (implementer[1], implementer[2], implementer[0]),
        )
        conn.execute(
            "UPDATE scheduler_usage_publication_items SET role = ?, stage = ? WHERE attempt_id = ?",
            (reviewer[1], reviewer[2], reviewer[0]),
        )
        payload = conn.execute(
            "SELECT payload FROM scheduler_usage_publication_versions WHERE revision_id = ?",
            (first.revision_id,),
        ).fetchone()[0]
        changed = json.loads(payload)
        changed["corrected_known_total"] = 999
        conn.execute(
            "UPDATE scheduler_usage_publication_versions SET payload = ? WHERE revision_id = ?",
            (json.dumps(changed), first.revision_id),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid"):
        scheduler_usage(successor, **scheduler_paths)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_publication_versions SET payload = ? WHERE revision_id = ?",
            (payload, first.revision_id),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    later_repo = scheduler_paths["artifact_root"].parent / "later-rollback-repo"
    later_repo.mkdir()
    subprocess.run(["git", "init"], cwd=later_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    from tests.conftest import FIXTURE_REPO

    for relative in (
        "ai_dev_loop.yaml",
        "docs/plans/sample-plan.md",
        "docs/plans/prompt_sample-plan.txt",
    ):
        destination = later_repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            (FIXTURE_REPO / relative).read_text(encoding="utf-8"), encoding="utf-8"
        )
    subprocess.run(["git", "add", "."], cwd=later_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "later fixture"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    _complete_codex(
        later_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=[
            {"input_tokens": 8, "cached_input_tokens": 0, "output_tokens": 2, "total_tokens": 10}
        ],
        review_usage=[{"input_tokens": 4, "cached_input_tokens": 0, "output_tokens": 1}],
    )
    _checkpoint(scheduler_paths["db_path"])
    fresh = _preview(scheduler_paths, batch_size=100)
    second = _apply(scheduler_paths, fresh.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        previous = conn.execute(
            """
            SELECT previous_revision_id FROM scheduler_usage_publication_versions
            WHERE revision_id = ?
            """,
            (second.revision_id,),
        ).fetchone()[0]
        conn.execute(
            """
            UPDATE scheduler_usage_publication_items
            SET contribution_payload = '{"provider":"codex"}'
            WHERE revision_id = ? AND contribution_payload IS NOT NULL
            """,
            (first.revision_id,),
        )
        conn.commit()
    assert previous == first.revision_id
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid|missing|corrupt"):
        _revert(scheduler_paths, second.revision_id, fresh.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert active == second.revision_id
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f06_competing_resume_cannot_clear_live_writer(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    paused, release = _pause_barrier(monkeypatch, "after_batch_commit")
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _apply(scheduler_paths, digest, batch_size=1)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=writer)
    worker.start()
    assert paused.wait(timeout=30)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id, token, pid = conn.execute(
            "SELECT job_id, writer_token, writer_pid FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
    with pytest.raises(SchedulerEngineError, match="writer"):
        _resume(
            scheduler_paths,
            job_id,
            batch_size=1,
            artifact_root=tmp_path / "missing-resume-artifacts",
        )
    with pytest.raises(SchedulerEngineError, match="writer"):
        _resume(scheduler_paths, job_id, batch_size=1)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        current = conn.execute(
            """
            SELECT writer_token, writer_pid, status
            FROM scheduler_usage_recalculate_jobs WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
    assert current == (token, pid, "running")
    release.set()
    worker.join(timeout=60)
    assert errors == []
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f07_publish_validation_conflicts_are_durable(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    paused, release = _pause_barrier(monkeypatch, "after_candidate_verify")
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _apply(scheduler_paths, digest)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=writer)
    worker.start()
    assert paused.wait(timeout=30)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        original = conn.execute(
            "SELECT observation_id, payload_sha256 FROM scheduler_usage_observations"
        ).fetchall()
        conn.execute(
            "UPDATE scheduler_usage_observations SET payload_sha256 = ?",
            ("11" * 32,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    release.set()
    worker.join(timeout=30)
    assert errors
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        status, codes, token = conn.execute(
            "SELECT status, diagnostic_codes, writer_token FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
        public = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        for observation_id, digest_value in original:
            conn.execute(
                "UPDATE scheduler_usage_observations SET payload_sha256 = ? WHERE observation_id = ?",
                (digest_value, observation_id),
            )
        conn.commit()
    assert status == "conflict"
    assert token is None
    assert public is None
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="proposal"):
        _resume(scheduler_paths, job_id)
    assert _lineage_total(scheduler_paths, successor) == 470
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_candidate_verify"):
        _apply(scheduler_paths, digest, barrier="after_candidate_verify")
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute(
            """
            SELECT job_id FROM scheduler_usage_recalculate_jobs
            WHERE status != 'conflict' ORDER BY created_at DESC LIMIT 1
            """
        ).fetchone()[0]
        conn.execute(
            """
            UPDATE scheduler_usage_recalculate_items
            SET candidate_payload = '{'
            WHERE job_id = ? AND status = 'candidate'
            """,
            (job_id,),
        )
        conn.commit()
    with pytest.raises(SchedulerEngineError, match="candidate"):
        _resume(scheduler_paths, job_id)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        status = conn.execute(
            "SELECT status FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
    assert status == "conflict"
    assert _lineage_total(scheduler_paths, successor) == 470


def test_f08_session_dependencies_without_identity_rows(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    published = _apply(scheduler_paths, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        keys = [
            str(row[0])
            for row in conn.execute(
                """
                SELECT session_key FROM scheduler_usage_publication_items
                WHERE session_key IS NOT NULL
                """
            )
        ]
        identities = [
            str(row[0])
            for row in conn.execute("SELECT session_key FROM scheduler_codex_usage_identities")
        ]
        conn.execute("DELETE FROM scheduler_codex_usage_identities")
        conn.commit()
    assert keys
    assert set(keys) <= set(identities)
    _checkpoint(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            """
            INSERT INTO scheduler_codex_usage_identities(attempt_id, session_key)
            VALUES ('later-historical-session', ?)
            """,
            (keys[0],),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="dependent"):
        _revert(scheduler_paths, published.revision_id, preview.proposal_digest)
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f08_cursor_only_cut_allows_independent_codex(
    git_repo, isolated_xdg, scheduler_paths, fake_clis, monkeypatch, tmp_path
) -> None:
    fake_clis["codex_models_file"].write_text(
        json.dumps(
            {
                "models": [
                    {"id": "gpt-5.5", "supported_reasoning_efforts": ["xhigh"]},
                    {"id": "gpt-5.6-sol", "supported_reasoning_efforts": ["high"]},
                    {"id": "gpt-6.1-sol", "supported_reasoning_efforts": ["high"]},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv("FAKE_CURSOR_SDK_USAGE_JSON", json.dumps(_CURSOR_VECTOR))
    run_id, db, artifacts, store, tick = _submit_sdk_run(
        git_repo, isolated_xdg, monkeypatch, tmp_path, short_name="Cursor publication"
    )
    _tick_until_kind(tick, store, run_id, "completed", "completed_with_residual_risk")
    _checkpoint(db)
    paths = {"db_path": db, "artifact_root": artifacts}
    preview = _preview(paths, batch_size=100)
    published = _apply(paths, preview.proposal_digest)
    later_repo = tmp_path / "later-cursor-repo"
    later_repo.mkdir()
    subprocess.run(["git", "init"], cwd=later_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    from tests.conftest import FIXTURE_REPO

    for relative in (
        "ai_dev_loop.yaml",
        "docs/plans/sample-plan.md",
        "docs/plans/prompt_sample-plan.txt",
    ):
        destination = later_repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            (FIXTURE_REPO / relative).read_text(encoding="utf-8"), encoding="utf-8"
        )
    subprocess.run(["git", "add", "."], cwd=later_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "later fixture"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SESSION_ID", "019def00-0000-0000-0000-0000000000e1")
    monkeypatch.setenv("FAKE_CODEX_REVIEWER_SESSION_ID", "019def00-0000-0000-0000-0000000000e2")
    later, _state = _complete_codex(
        later_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=[
            {"input_tokens": 8, "cached_input_tokens": 0, "output_tokens": 2, "total_tokens": 10}
        ],
        review_usage=[{"input_tokens": 4, "cached_input_tokens": 0, "output_tokens": 1}],
    )
    later_total = scheduler_usage(later, **scheduler_paths).direct.known_total_tokens
    reverted = _revert(paths, published.revision_id, preview.proposal_digest)
    assert reverted.published is False
    assert scheduler_usage(later, **scheduler_paths).direct.known_total_tokens == later_total
    assert scheduler_usage(run_id, **paths).direct.known_total_tokens is not None


def test_f12_dashboard_publication_reads_are_scoped(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    _apply(scheduler_paths, preview.proposal_digest)
    later_repo = tmp_path / "later-dashboard-repo"
    later_repo.mkdir()
    subprocess.run(["git", "init"], cwd=later_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    from tests.conftest import FIXTURE_REPO

    for relative in (
        "ai_dev_loop.yaml",
        "docs/plans/sample-plan.md",
        "docs/plans/prompt_sample-plan.txt",
    ):
        destination = later_repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            (FIXTURE_REPO / relative).read_text(encoding="utf-8"), encoding="utf-8"
        )
    subprocess.run(["git", "add", "."], cwd=later_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "later fixture"],
        cwd=later_repo,
        check=True,
        capture_output=True,
    )
    later, _state = _complete_codex(
        later_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=[
            {"input_tokens": 8, "cached_input_tokens": 0, "output_tokens": 2, "total_tokens": 10}
        ],
        review_usage=[{"input_tokens": 4, "cached_input_tokens": 0, "output_tokens": 1}],
    )
    _checkpoint(scheduler_paths["db_path"])
    later_report = scheduler_usage(later, **scheduler_paths)
    assert "history_publication_v1" not in later_report.direct.diagnostics
    historical = scheduler_usage(successor, **scheduler_paths)
    assert "history_publication_v1" in historical.recovery_lineage.diagnostics
    authenticated: list[str] = []
    original = publication_store._authenticate_item

    def counted(conn, revision_id, row):
        authenticated.append(str(row["run_id"]))
        return original(conn, revision_id, row)

    monkeypatch.setattr(publication_store, "_authenticate_item", counted)
    _dashboard_total(scheduler_paths, later)
    assert later in authenticated or authenticated == []
    assert successor not in authenticated
    cohort_before = token_usage_queries(
        db_path=scheduler_paths["db_path"], artifact_root=scheduler_paths["artifact_root"]
    )
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        start = conn.execute(
            "SELECT MIN(launch_requested_at) FROM scheduler_attempts WHERE launch_requested_at IS NOT NULL"
        ).fetchone()[0]
    moment = datetime.fromisoformat(str(start).replace("Z", "+00:00"))
    filters = DashboardFilters.parse(
        from_value=(moment - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        to_value=(moment + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        time_zone="UTC",
    )
    cohort = cohort_before.query(filters, None)
    cancelled = token_usage_queries(
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
        cancelled=lambda: True,
    )
    with pytest.raises(DashboardReadError):
        cancelled.query(filters, successor)
    again = cohort_before.query(filters, None)
    assert again.source.known_total_tokens == cohort.source.known_total_tokens


def test_f13_durable_retries_survive_source_loss_and_later_activity(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    with pytest.raises(UsageRecalculateBarrier, match="after_activate_before_receipt"):
        _apply(scheduler_paths, preview.proposal_digest, barrier="after_activate_before_receipt")
    hidden = tmp_path / "hidden-artifacts"
    scheduler_paths["artifact_root"].rename(hidden)
    retry = _apply(scheduler_paths, preview.proposal_digest)
    assert retry.published is True
    assert retry.corrected_known_total == preview.summary.corrected_known_total
    hidden.rename(scheduler_paths["artifact_root"])
    later = _submit(git_repo, scheduler_paths, prompt="later durable retry")
    start_run(later, db_path=scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    again = _apply(scheduler_paths, preview.proposal_digest)
    assert again.published is True
    assert again.corrected_known_total == preview.summary.corrected_known_total
    current = _preview(scheduler_paths, batch_size=100)
    assert again.corrected_known_total != current.summary.corrected_known_total or (
        again.proposal_digest == preview.proposal_digest
    )
    published = again
    _revert(scheduler_paths, published.revision_id, preview.proposal_digest)
    scheduler_paths["artifact_root"].rename(hidden)
    withdrawn = _apply(scheduler_paths, preview.proposal_digest)
    assert withdrawn.published is False
    assert "withdrawn" in withdrawn.diagnostics
    assert withdrawn.corrected_known_total == preview.summary.corrected_known_total
    hidden.rename(scheduler_paths["artifact_root"])
    resumed = _resume(scheduler_paths, published.job_id or retry.job_id or "")
    assert resumed.published is False
    assert "withdrawn" in resumed.diagnostics
    assert _lineage_total(scheduler_paths, successor) == 470
    fresh = _preview(scheduler_paths, batch_size=100)
    republished = _apply(scheduler_paths, fresh.proposal_digest)
    assert republished.published is True
    stale = _apply(scheduler_paths, preview.proposal_digest)
    assert stale.published is False
    assert "withdrawn" in stale.diagnostics


def test_f11_reader_spans_activation_and_rollback_between_revisions(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    first = _apply(scheduler_paths, preview.proposal_digest)
    assert first.revision_id is not None
    assert _lineage_total(scheduler_paths, successor) == 210
    later_repo = tmp_path / "later-spanning-reader-repo"
    _init_later_repo(later_repo)
    _complete_later_codex(later_repo, scheduler_paths, monkeypatch)
    second_preview = _preview(scheduler_paths, batch_size=100)
    paused, release = _pause_barrier(monkeypatch, "before_activate")
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _apply(scheduler_paths, second_preview.proposal_digest)
        except Exception as exc:
            errors.append(exc)

    observed_first = threading.Event()
    observed_second = threading.Event()
    observed_rollback = threading.Event()
    stop = threading.Event()
    spanned: list[int] = []
    reader_errors: list[BaseException] = []
    phase = {"name": "first"}

    def reader() -> None:
        try:
            while not stop.is_set():
                total = _lineage_total(scheduler_paths, successor)
                if total is None:
                    raise AssertionError("spanning reader observed an empty lineage")
                if total != 210:
                    raise AssertionError(f"spanning reader observed {total}")
                spanned.append(total)
                if phase["name"] == "first":
                    observed_first.set()
                elif phase["name"] == "second":
                    observed_second.set()
                elif phase["name"] == "rollback":
                    observed_rollback.set()
        except BaseException as exc:
            reader_errors.append(exc)

    watcher = threading.Thread(target=reader)
    watcher.start()
    assert observed_first.wait(timeout=10)
    worker = threading.Thread(target=writer)
    worker.start()
    assert paused.wait(timeout=30)
    assert _lineage_total(scheduler_paths, successor) == 210
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        active_before = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert active_before == first.revision_id
    release.set()
    worker.join(timeout=30)
    assert errors == []
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        second = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        digest = conn.execute(
            "SELECT proposal_digest FROM scheduler_usage_publication_versions WHERE revision_id = ?",
            (second,),
        ).fetchone()[0]
    assert second != first.revision_id
    phase["name"] = "second"
    assert observed_second.wait(timeout=10)
    rolled = _revert(scheduler_paths, second, digest)
    assert rolled.published is True
    assert rolled.revision_id == first.revision_id
    phase["name"] = "rollback"
    assert observed_rollback.wait(timeout=10)
    stop.set()
    watcher.join(timeout=10)
    assert reader_errors == []
    assert spanned
    assert set(spanned) == {210}
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        active_after = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert active_after == first.revision_id
    assert _lineage_total(scheduler_paths, successor) == 210


def _init_later_repo(path: Path) -> None:
    path.mkdir()
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=path,
        check=True,
        capture_output=True,
    )
    from tests.conftest import FIXTURE_REPO

    for relative in (
        "ai_dev_loop.yaml",
        "docs/plans/sample-plan.md",
        "docs/plans/prompt_sample-plan.txt",
    ):
        destination = path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            (FIXTURE_REPO / relative).read_text(encoding="utf-8"), encoding="utf-8"
        )
    subprocess.run(["git", "add", "."], cwd=path, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "later fixture"], cwd=path, check=True, capture_output=True
    )


def _complete_later_codex(later_repo, scheduler_paths, monkeypatch) -> None:
    _complete_codex(
        later_repo,
        scheduler_paths,
        monkeypatch,
        implementer_usage=[
            {"input_tokens": 8, "cached_input_tokens": 0, "output_tokens": 2, "total_tokens": 10}
        ],
        review_usage=[{"input_tokens": 4, "cached_input_tokens": 0, "output_tokens": 1}],
    )
    _checkpoint(scheduler_paths["db_path"])


def test_f04_cleared_pointer_does_not_restore_historical_figures(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    published = _apply(scheduler_paths, preview.proposal_digest)
    assert _lineage_total(scheduler_paths, successor) == 210
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_publication_active SET revision_id = NULL WHERE scope = 'all'"
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid"):
        scheduler_usage(successor, **scheduler_paths)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_publication_active SET revision_id = ? WHERE scope = 'all'",
            (published.revision_id,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    assert _lineage_total(scheduler_paths, successor) == 210
    _revert(scheduler_paths, published.revision_id, preview.proposal_digest)
    assert _lineage_total(scheduler_paths, successor) == 470


def test_f04_damaged_base_after_approval_blocks_successor(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    first_preview = _preview(scheduler_paths, batch_size=100)
    first = _apply(scheduler_paths, first_preview.proposal_digest)
    later_repo = tmp_path / "later-damaged-base-repo"
    _init_later_repo(later_repo)
    _complete_later_codex(later_repo, scheduler_paths, monkeypatch)
    approved = _preview(scheduler_paths, batch_size=100)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            """
            UPDATE scheduler_usage_publication_items
            SET contribution_payload = '{"provider":"codex"}'
            WHERE revision_id = ? AND contribution_payload IS NOT NULL
            """,
            (first.revision_id,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid"):
        scheduler_usage(successor, **scheduler_paths)
    with pytest.raises(SchedulerEngineError, match="invalid"):
        _apply(scheduler_paths, approved.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert versions == 1
    assert active == first.revision_id


def test_f04_damaged_base_inside_activation_blocks_successor(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    first_preview = _preview(scheduler_paths, batch_size=100)
    first = _apply(scheduler_paths, first_preview.proposal_digest)
    later_repo = tmp_path / "later-activation-base-repo"
    _init_later_repo(later_repo)
    _complete_later_codex(later_repo, scheduler_paths, monkeypatch)
    second_preview = _preview(scheduler_paths, batch_size=100)
    paused, release = _pause_barrier(monkeypatch, "before_activate")
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _apply(scheduler_paths, second_preview.proposal_digest)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=writer)
    worker.start()
    assert paused.wait(timeout=30)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            """
            UPDATE scheduler_usage_publication_items
            SET contribution_payload = '{"provider":"codex"}'
            WHERE revision_id = ? AND contribution_payload IS NOT NULL
            """,
            (first.revision_id,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    release.set()
    worker.join(timeout=30)
    assert errors
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        status = conn.execute(
            "SELECT status FROM scheduler_usage_recalculate_jobs ORDER BY created_at DESC LIMIT 1"
        ).fetchone()[0]
    assert versions == 1
    assert active == first.revision_id
    assert status == "conflict"
    with pytest.raises(SchedulerEngineError, match="invalid"):
        scheduler_usage(successor, **scheduler_paths)


def test_f04_healthy_rollback_between_corrected_revisions(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    first_preview = _preview(scheduler_paths, batch_size=100)
    first = _apply(scheduler_paths, first_preview.proposal_digest)
    later_repo = tmp_path / "later-healthy-rollback-repo"
    _init_later_repo(later_repo)
    _complete_later_codex(later_repo, scheduler_paths, monkeypatch)
    second_preview = _preview(scheduler_paths, batch_size=100)
    second = _apply(scheduler_paths, second_preview.proposal_digest)
    rolled = _revert(scheduler_paths, second.revision_id, second_preview.proposal_digest)
    assert rolled.published is True
    assert rolled.revision_id == first.revision_id
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f07_frozen_job_metadata_and_conflict_items_are_terminal(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        _apply(scheduler_paths, digest, batch_size=1, barrier="after_batch_commit")
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id, batch_size, max_attempts = conn.execute(
            "SELECT job_id, batch_size, max_attempts FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
        conn.execute(
            "UPDATE scheduler_usage_recalculate_jobs SET base_revision = ? WHERE job_id = ?",
            ("ab" * 32, job_id),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="proposal|stale|selection"):
        _resume(scheduler_paths, job_id, batch_size=batch_size, max_attempts=max_attempts)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        status, token = conn.execute(
            "SELECT status, writer_token FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert status == "conflict"
    assert token is None
    assert active is None
    with pytest.raises(SchedulerEngineError, match="proposal"):
        _resume(scheduler_paths, job_id, batch_size=batch_size, max_attempts=max_attempts)
    assert _lineage_total(scheduler_paths, successor) == 470
    _checkpoint(scheduler_paths["db_path"])

    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        _apply(scheduler_paths, digest, batch_size=1, barrier="after_batch_commit")
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute(
            """
            SELECT job_id FROM scheduler_usage_recalculate_jobs
            WHERE status != 'conflict' ORDER BY created_at DESC LIMIT 1
            """
        ).fetchone()[0]
        conn.execute(
            "UPDATE scheduler_usage_recalculate_jobs SET base_revision = ? WHERE job_id = ?",
            ("cd" * 32, job_id),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="proposal|stale|selection"):
        _apply(scheduler_paths, digest, batch_size=1)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        status = conn.execute(
            "SELECT status FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert status == "conflict"
    assert active is None
    _checkpoint(scheduler_paths["db_path"])

    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        _apply(scheduler_paths, digest, batch_size=1, barrier="after_batch_commit")
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute(
            """
            SELECT job_id FROM scheduler_usage_recalculate_jobs
            WHERE status != 'conflict' ORDER BY created_at DESC LIMIT 1
            """
        ).fetchone()[0]
        conn.execute(
            """
            UPDATE scheduler_usage_recalculate_items
            SET status = 'conflict'
            WHERE job_id = ? AND status = 'candidate'
            """,
            (job_id,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="proposal|candidate"):
        _resume(scheduler_paths, job_id, batch_size=1)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        status, token = conn.execute(
            "SELECT status, writer_token FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert status == "conflict"
    assert token is None
    assert active is None
    with pytest.raises(SchedulerEngineError, match="proposal"):
        _resume(scheduler_paths, job_id, batch_size=1)
    _checkpoint(scheduler_paths["db_path"])
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        _apply(scheduler_paths, digest, batch_size=1, barrier="after_batch_commit")
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute(
            """
            SELECT job_id FROM scheduler_usage_recalculate_jobs
            WHERE status IN ('running', 'stopped') ORDER BY created_at DESC LIMIT 1
            """
        ).fetchone()[0]
    resumed = _resume(scheduler_paths, job_id, batch_size=1)
    assert resumed.published is True
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f13_tampered_receipt_totals_and_identity_are_rejected(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    published = _apply(scheduler_paths, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        payload = conn.execute(
            "SELECT payload FROM scheduler_usage_publication_receipts WHERE action = 'publish'"
        ).fetchone()[0]
        changed = json.loads(payload)
        changed["corrected_known_total"] = 999999
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (json.dumps(changed),),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid|receipt"):
        _apply(scheduler_paths, preview.proposal_digest)
    with pytest.raises(SchedulerEngineError, match="invalid|receipt"):
        _resume(scheduler_paths, published.job_id or "")
    assert _lineage_total(scheduler_paths, successor) == 210
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (payload,),
        )
        conn.execute(
            """
            UPDATE scheduler_usage_publication_receipts
            SET revision_id = ? WHERE action = 'publish'
            """,
            ("ef" * 32,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid|receipt|missing"):
        _apply(scheduler_paths, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            """
            UPDATE scheduler_usage_publication_receipts
            SET revision_id = ? WHERE action = 'publish'
            """,
            (published.revision_id,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    retry = _apply(scheduler_paths, preview.proposal_digest)
    assert retry.published is True
    assert retry.corrected_known_total == 210
    _revert(scheduler_paths, published.revision_id, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        payload = conn.execute(
            "SELECT payload FROM scheduler_usage_publication_receipts WHERE action = 'publish'"
        ).fetchone()[0]
        changed = json.loads(payload)
        changed["corrected_known_total"] = 999999
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (json.dumps(changed),),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid|receipt"):
        _apply(scheduler_paths, preview.proposal_digest)
    with pytest.raises(SchedulerEngineError, match="invalid|receipt"):
        _resume(scheduler_paths, published.job_id or "")
    assert _lineage_total(scheduler_paths, successor) == 470
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
    assert versions == 1


def test_f12_large_publication_membership_is_scoped_and_cancellable(
    isolated_xdg: Path,
) -> None:
    from ai_dev_loop.scheduler.application.token_usage_query import TokenUsageScopeLimit
    from ai_dev_loop.scheduler.domain.usage_facts import canonical_json, canonical_sha256
    from ai_dev_loop.scheduler.domain.usage_publication import receipt_digest, revision_digest
    from ai_dev_loop.scheduler.infrastructure.usage_publication import (
        load_active_publication,
        payload_text_sha256,
        publication_membership_digest,
    )

    database = isolated_xdg / "state" / "ai_dev_loop" / "engine.sqlite3"
    database.parent.mkdir(parents=True)
    SqliteSchedulerStore(database)
    records = []
    for index in range(240):
        original = canonical_json({"total_tokens": index})
        records.append(
            {
                "attempt_id": f"attempt-{index:04d}",
                "run_id": "requested-run" if index == 0 else f"other-run-{index:04d}",
                "provider": None,
                "role": None,
                "stage": None,
                "classification": "unknown",
                "coverage": "unknown",
                "contribution_payload": None,
                "original_payload": original,
                "diagnostics": "[]",
                "session_key": None,
                "previous_attempt_id": None,
                "configured_model": None,
                "inference": 0,
            }
        )
    membership = publication_membership_digest(records)
    version_payload = {
        "original_known_total": 0,
        "corrected_known_total": 0,
        "attempts": len(records),
        "membership_digest": membership,
    }
    proposal = "11" * 32
    revision_id = revision_digest(
        proposal_digest=proposal,
        input_digest="22" * 32,
        base_revision="33" * 32,
        attempt_set="44" * 32,
        previous_revision_id="historical",
        membership_digest=membership,
        payload_digest=canonical_sha256(version_payload),
    )
    with sqlite3.connect(database) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute(
            """
            INSERT INTO scheduler_usage_publication_versions(
                revision_id, algorithm_version, proposal_digest, input_digest,
                base_revision, attempt_set_digest, previous_revision_id, payload, created_at
            ) VALUES (?, 'history-recalculate-v1', ?, ?, ?, ?, 'historical', ?, '2026-01-01T00:00:00Z')
            """,
            (
                revision_id,
                proposal,
                "22" * 32,
                "33" * 32,
                "44" * 32,
                canonical_json(version_payload),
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
                    payload_text_sha256(record["original_payload"]),
                    record["diagnostics"],
                    record["session_key"],
                    record["previous_attempt_id"],
                    record["configured_model"],
                    record["inference"],
                ),
            )
        conn.execute(
            """
            UPDATE scheduler_usage_publication_active
            SET revision_id = ?, previous_revision_id = NULL, generation = 1
            """,
            (revision_id,),
        )
        receipt = {
            "schema_version": 1,
            "algorithm_version": "history-recalculate-v1",
            "mode": "apply",
            "scope": "all",
            "job_id": "ab" * 16,
            "job_status": "completed",
            "revision_id": revision_id,
            "previous_revision_id": "historical",
            "proposal_digest": proposal,
            "input_digest": "22" * 32,
            "base_revision": "33" * 32,
            "attempt_set_digest": "44" * 32,
            "published": True,
            "diagnostics": [],
            "original_known_total": 0,
            "corrected_known_total": 0,
            "fit_to_publish": True,
            "inventory_complete": True,
        }
        receipt_id = receipt_digest(
            action="publish",
            source_revision_id="historical",
            destination_revision_id=revision_id,
            proposal_digest=proposal,
            job_id="ab" * 16,
            generation=1,
        )
        conn.execute(
            """
            INSERT INTO scheduler_usage_publication_receipts(
                receipt_id, action, revision_id, previous_revision_id, proposal_digest,
                job_id, generation, payload, created_at
            ) VALUES (?, 'publish', ?, 'historical', ?, ?, 1, ?, '2026-01-01T00:00:00Z')
            """,
            (receipt_id, revision_id, proposal, "ab" * 16, canonical_json(receipt)),
        )
        conn.commit()
        statements: list[str] = []
        conn.set_trace_callback(statements.append)
        loaded = load_active_publication(conn, run_ids=("later-unrelated-run",))
        conn.set_trace_callback(None)
    assert loaded is not None
    assert loaded[1] == {}
    payload_selects = [
        sql
        for sql in statements
        if "scheduler_usage_publication_items" in sql and "SELECT *" in sql
    ]
    membership_selects = [
        sql
        for sql in statements
        if "contribution_sha256" in sql and "contribution_payload" not in sql
    ]
    assert membership_selects
    assert payload_selects
    assert all("later-unrelated-run" in sql or "run_id IN" in sql for sql in payload_selects)
    checkpoints = {"count": 0}

    def cancel() -> None:
        checkpoints["count"] += 1
        if checkpoints["count"] >= 8:
            raise TokenUsageScopeLimit

    with sqlite3.connect(database) as conn:
        conn.row_factory = sqlite3.Row
        with pytest.raises(TokenUsageScopeLimit):
            load_active_publication(conn, run_ids=("later-unrelated-run",), checkpoint=cancel)
    assert checkpoints["count"] >= 8
    with sqlite3.connect(database) as conn:
        conn.execute(
            """
            UPDATE scheduler_usage_publication_items
            SET original_sha256 = ?
            WHERE attempt_id = 'attempt-0239'
            """,
            ("ff" * 32,),
        )
        conn.commit()
        conn.row_factory = sqlite3.Row
        with pytest.raises(SchedulerEngineError, match="invalid"):
            load_active_publication(conn, run_ids=("later-unrelated-run",))


def _limit_sql_variables(monkeypatch, limit: int) -> None:
    original = SqliteSchedulerStore._configure

    def configure(self, conn: sqlite3.Connection) -> None:
        original(self, conn)
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, limit)

    monkeypatch.setattr(SqliteSchedulerStore, "_configure", configure)


def test_f15_revert_membership_stays_within_sqlite_variable_limit(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    published = _apply(scheduler_paths, preview.proposal_digest)
    assert published.revision_id is not None
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        item_count = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_items WHERE revision_id = ?",
            (published.revision_id,),
        ).fetchone()[0]
    # Revert receipt inserts bind 9 parameters. A membership query that bound
    # every published attempt id twice would need 2 * item_count variables.
    revert_limit = 9
    assert item_count * 2 > revert_limit
    _limit_sql_variables(monkeypatch, revert_limit)
    reverted = _revert(scheduler_paths, published.revision_id, preview.proposal_digest)
    assert reverted.published is False
    assert _lineage_total(scheduler_paths, successor) == 470
    _limit_sql_variables(monkeypatch, 32766)
    republished = _apply(scheduler_paths, _preview_digest(scheduler_paths))
    independent = _submit(git_repo, scheduler_paths, prompt="later independent under limit")
    start_run(independent, db_path=scheduler_paths["db_path"])
    _checkpoint(scheduler_paths["db_path"])
    _limit_sql_variables(monkeypatch, revert_limit)
    reverted_again = _revert(scheduler_paths, republished.revision_id, republished.proposal_digest)
    assert reverted_again.published is False
    assert _lineage_total(scheduler_paths, successor) == 470
    _limit_sql_variables(monkeypatch, 32766)
    published_final = _apply(scheduler_paths, _preview_digest(scheduler_paths))
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        session = conn.execute(
            "SELECT session_key FROM scheduler_codex_usage_identities LIMIT 1"
        ).fetchone()
        assert session is not None
        conn.execute(
            """
            INSERT INTO scheduler_codex_usage_identities(attempt_id, session_key)
            VALUES ('later-dependent-limit', ?)
            """,
            (str(session[0]),),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    _limit_sql_variables(monkeypatch, revert_limit)
    with pytest.raises(SchedulerEngineError, match="dependent"):
        _revert(scheduler_paths, published_final.revision_id, published_final.proposal_digest)
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f16_contradictory_session_identity_blocks_publication(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        identity = conn.execute(
            """
            SELECT attempt_id, session_key FROM scheduler_codex_usage_identities
            LIMIT 1
            """
        ).fetchone()
        assert identity is not None
        conn.execute(
            "UPDATE scheduler_codex_usage_identities SET session_key = ? WHERE attempt_id = ?",
            ("ab" * 32, identity[0]),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    changed = _preview(scheduler_paths, batch_size=100)
    assert changed.fit_to_publish is False
    assert changed.proposal_digest != preview.proposal_digest
    with pytest.raises(SchedulerEngineError, match="digest|fit|conflict|proposal"):
        _apply(scheduler_paths, preview.proposal_digest)
    assert _lineage_total(scheduler_paths, successor) == 470
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        conn.execute(
            "UPDATE scheduler_codex_usage_identities SET session_key = ? WHERE attempt_id = ?",
            (identity[1], identity[0]),
        )
        conn.commit()
    assert versions == 0
    assert active is None
    _checkpoint(scheduler_paths["db_path"])
    restored = _preview(scheduler_paths, batch_size=100)
    paused, release = _pause_barrier(monkeypatch, "before_activate")
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _apply(scheduler_paths, restored.proposal_digest)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=writer)
    worker.start()
    assert paused.wait(timeout=30)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_codex_usage_identities SET session_key = ? WHERE attempt_id = ?",
            ("cd" * 32, identity[0]),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    release.set()
    worker.join(timeout=30)
    assert errors
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        status, codes, token = conn.execute(
            """
            SELECT status, diagnostic_codes, writer_token
            FROM scheduler_usage_recalculate_jobs
            ORDER BY created_at DESC LIMIT 1
            """
        ).fetchone()
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
    assert status == "conflict"
    assert token is None
    assert "source_changed" in codes or "publication_stale" in codes
    assert versions == 0
    assert active is None
    assert _lineage_total(scheduler_paths, successor) == 470


def test_f16_missing_identity_rows_still_publish(git_repo, scheduler_paths, monkeypatch) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute("DELETE FROM scheduler_codex_usage_identities")
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    preview = _preview(scheduler_paths, batch_size=100)
    published = _apply(scheduler_paths, preview.proposal_digest)
    assert published.published is True
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f07_source_conflict_requires_fresh_approval(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        _apply(scheduler_paths, digest, batch_size=1, barrier="after_batch_commit")
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        original = conn.execute(
            "SELECT observation_id, payload_sha256 FROM scheduler_usage_observations"
        ).fetchall()
        conn.execute(
            "UPDATE scheduler_usage_observations SET payload_sha256 = ?",
            ("cd" * 32,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="digest|proposal|source"):
        _apply(scheduler_paths, digest, batch_size=1)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        status, token = conn.execute(
            "SELECT status, writer_token FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        for observation_id, digest_value in original:
            conn.execute(
                "UPDATE scheduler_usage_observations SET payload_sha256 = ? WHERE observation_id = ?",
                (digest_value, observation_id),
            )
        conn.commit()
    assert status == "conflict"
    assert token is None
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="proposal|digest"):
        _resume(scheduler_paths, job_id, batch_size=1)
    with pytest.raises(SchedulerEngineError, match="digest|proposal"):
        _apply(scheduler_paths, digest, batch_size=1)
    assert _lineage_total(scheduler_paths, successor) == 470
    fresh = _preview_digest(scheduler_paths)
    assert fresh != digest
    published = _apply(scheduler_paths, fresh)
    assert published.published is True
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f07_restored_source_cannot_reuse_conflicted_digest(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        _apply(scheduler_paths, digest, batch_size=1, barrier="after_batch_commit")
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        job_id = conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        original = conn.execute(
            "SELECT observation_id, payload_sha256 FROM scheduler_usage_observations"
        ).fetchall()
        conn.execute(
            "UPDATE scheduler_usage_observations SET payload_sha256 = ?",
            ("ef" * 32,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="proposal|source"):
        _resume(scheduler_paths, job_id, batch_size=1)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        status = conn.execute(
            "SELECT status FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()[0]
        for observation_id, digest_value in original:
            conn.execute(
                "UPDATE scheduler_usage_observations SET payload_sha256 = ? WHERE observation_id = ?",
                (digest_value, observation_id),
            )
        conn.commit()
    assert status == "conflict"
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="digest|proposal"):
        _apply(scheduler_paths, digest, batch_size=1)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        jobs = conn.execute("SELECT COUNT(*) FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
    assert jobs == 1
    assert versions == 0
    assert _lineage_total(scheduler_paths, successor) == 470
    fresh = _preview_digest(scheduler_paths)
    assert fresh != digest
    published = _apply(scheduler_paths, fresh)
    assert published.published is True
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f13_contradictory_job_and_receipt_state_are_rejected(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    published = _apply(scheduler_paths, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_recalculate_jobs SET status = 'conflict' WHERE job_id = ?",
            (published.job_id,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid|receipt|conflict|proposal"):
        _apply(scheduler_paths, preview.proposal_digest)
    with pytest.raises(SchedulerEngineError, match="invalid|receipt|conflict|proposal"):
        _resume(scheduler_paths, published.job_id or "")
    assert _lineage_total(scheduler_paths, successor) == 210
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_recalculate_jobs SET status = 'completed' WHERE job_id = ?",
            (published.job_id,),
        )
        payload = conn.execute(
            "SELECT payload FROM scheduler_usage_publication_receipts WHERE action = 'publish'"
        ).fetchone()[0]
        changed = json.loads(payload)
        changed["mode"] = "revert"
        changed["job_status"] = "conflict"
        changed["published"] = False
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (json.dumps(changed),),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid|receipt"):
        _apply(scheduler_paths, preview.proposal_digest)
    with pytest.raises(SchedulerEngineError, match="invalid|receipt"):
        _resume(scheduler_paths, published.job_id or "")
    assert _lineage_total(scheduler_paths, successor) == 210
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (payload,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    retry = _apply(scheduler_paths, preview.proposal_digest)
    assert retry.published is True
    assert retry.job_id == published.job_id
    _revert(scheduler_paths, published.revision_id, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        payload = conn.execute(
            "SELECT payload FROM scheduler_usage_publication_receipts WHERE action = 'publish'"
        ).fetchone()[0]
        changed = json.loads(payload)
        changed["mode"] = "revert"
        changed["job_status"] = "conflict"
        changed["published"] = False
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (json.dumps(changed),),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid|receipt"):
        _apply(scheduler_paths, preview.proposal_digest)
    with pytest.raises(SchedulerEngineError, match="invalid|receipt"):
        _resume(scheduler_paths, published.job_id or "")
    assert _lineage_total(scheduler_paths, successor) == 470
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (payload,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    withdrawn = _apply(scheduler_paths, preview.proposal_digest)
    assert withdrawn.published is False
    assert "withdrawn" in withdrawn.diagnostics
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "DELETE FROM scheduler_usage_recalculate_jobs WHERE job_id = ?",
            (published.job_id,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="invalid|receipt"):
        _apply(scheduler_paths, preview.proposal_digest)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
    assert versions == 1
    assert _lineage_total(scheduler_paths, successor) == 470


def _cli_usage(args: list[str]):
    return _RUNNER.invoke(app, ["scheduler", "usage-recalculate", *args])


def _job_evidence(database: Path) -> tuple[object, ...]:
    with sqlite3.connect(database) as conn:
        job = conn.execute(
            """
            SELECT job_id, status, batch_size, max_attempts, high_water,
                   writer_token, writer_pid, diagnostic_codes, expected_digest
            FROM scheduler_usage_recalculate_jobs
            ORDER BY created_at DESC LIMIT 1
            """
        ).fetchone()
        active = conn.execute(
            "SELECT revision_id, generation FROM scheduler_usage_publication_active"
        ).fetchone()
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
    return (job, active, versions)


def test_f17_incompatible_apply_bounds_leave_interrupted_job_resumable(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    digest = _preview_digest(scheduler_paths)
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        _apply(
            scheduler_paths,
            digest,
            batch_size=1,
            max_attempts=100000,
            barrier="after_batch_commit",
        )
    _checkpoint(scheduler_paths["db_path"])
    before = _job_evidence(scheduler_paths["db_path"])
    job_id = str(before[0][0])
    assert before[0][1] in {"running", "stopped"}
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        inventory = conn.execute("SELECT COUNT(*) FROM scheduler_attempts").fetchone()[0]
    assert inventory >= 5
    for args in (
        [
            "--all",
            "--apply",
            "--expected-digest",
            digest,
            "--batch-size",
            "1",
            "--max-attempts",
            "1",
        ],
        [
            "--all",
            "--apply",
            "--expected-digest",
            digest,
            "--batch-size",
            "1",
            "--max-attempts",
            str(inventory + 1),
        ],
        [
            "--all",
            "--apply",
            "--expected-digest",
            digest,
            "--batch-size",
            "2",
            "--max-attempts",
            "100000",
        ],
    ):
        rejected = _cli_usage(args)
        assert rejected.exit_code == 1, rejected.output
        assert "Traceback" not in rejected.output
        assert "bounds" in rejected.output
        assert _job_evidence(scheduler_paths["db_path"]) == before
        assert _preview_digest(scheduler_paths) == digest
        assert _lineage_total(scheduler_paths, successor) == 470
    resumed = _cli_usage(
        ["--resume", job_id, "--batch-size", "1", "--max-attempts", "100000", "--output", "json"]
    )
    assert resumed.exit_code == 0, resumed.output
    payload = json.loads(resumed.stdout)
    assert payload["published"] is True
    assert _lineage_total(scheduler_paths, successor) == 210


def test_f13_malformed_receipt_and_unfinished_job_are_rejected(
    git_repo, scheduler_paths, monkeypatch
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    preview = _preview(scheduler_paths, batch_size=100)
    published = _apply(scheduler_paths, preview.proposal_digest)
    job_id = published.job_id or ""
    _checkpoint(scheduler_paths["db_path"])
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        payload = conn.execute(
            "SELECT payload FROM scheduler_usage_publication_receipts WHERE action = 'publish'"
        ).fetchone()[0]
        changed = json.loads(payload)
        changed["mode"] = []
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (json.dumps(changed),),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    for args in (
        ["--all", "--apply", "--expected-digest", preview.proposal_digest],
        ["--resume", job_id],
    ):
        rejected = _cli_usage(args)
        assert rejected.exit_code == 1, rejected.output
        assert "Traceback" not in rejected.output
        assert "invalid" in rejected.output or "receipt" in rejected.output
        assert _job_evidence(scheduler_paths["db_path"])[0][1] == "completed"
        assert _preview_digest(scheduler_paths) != ""
        assert _lineage_total(scheduler_paths, successor) == 210
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        missing = json.loads(payload)
        missing.pop("diagnostics")
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (json.dumps(missing),),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    for args in (
        ["--all", "--apply", "--expected-digest", preview.proposal_digest],
        ["--resume", job_id],
    ):
        rejected = _cli_usage(args)
        assert rejected.exit_code == 1, rejected.output
        assert "Traceback" not in rejected.output
        assert _lineage_total(scheduler_paths, successor) == 210
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (payload,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    retry = _apply(scheduler_paths, preview.proposal_digest)
    assert retry.published is True
    assert retry.corrected_known_total == 210
    digest_after_publish = _preview_digest(scheduler_paths)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_recalculate_jobs SET status = 'stopped' WHERE job_id = ?",
            (job_id,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    stopped = _job_evidence(scheduler_paths["db_path"])
    rejected_resume = _cli_usage(["--resume", job_id])
    rejected_apply = _cli_usage(["--all", "--apply", "--expected-digest", preview.proposal_digest])
    assert rejected_resume.exit_code == 1, rejected_resume.output
    assert rejected_apply.exit_code == 1, rejected_apply.output
    assert "Traceback" not in rejected_resume.output
    assert "Traceback" not in rejected_apply.output
    assert _job_evidence(scheduler_paths["db_path"]) == stopped
    assert _preview_digest(scheduler_paths) == digest_after_publish
    assert _lineage_total(scheduler_paths, successor) == 210
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_recalculate_jobs SET status = 'running' WHERE job_id = ?",
            (job_id,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    running = _job_evidence(scheduler_paths["db_path"])
    rejected_running = _cli_usage(["--resume", job_id])
    assert rejected_running.exit_code == 1, rejected_running.output
    assert "Traceback" not in rejected_running.output
    assert _job_evidence(scheduler_paths["db_path"]) == running
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_recalculate_jobs SET status = 'completed' WHERE job_id = ?",
            (job_id,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    _revert(scheduler_paths, published.revision_id, preview.proposal_digest)
    withdrawn_digest = _preview_digest(scheduler_paths)
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        payload = conn.execute(
            "SELECT payload FROM scheduler_usage_publication_receipts WHERE action = 'publish'"
        ).fetchone()[0]
        changed = json.loads(payload)
        changed["mode"] = []
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (json.dumps(changed),),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    withdrawn_before = _job_evidence(scheduler_paths["db_path"])
    for args in (
        ["--all", "--apply", "--expected-digest", preview.proposal_digest],
        ["--resume", job_id],
    ):
        rejected = _cli_usage(args)
        assert rejected.exit_code == 1, rejected.output
        assert "Traceback" not in rejected.output
        assert _job_evidence(scheduler_paths["db_path"]) == withdrawn_before
        assert _preview_digest(scheduler_paths) == withdrawn_digest
        assert _lineage_total(scheduler_paths, successor) == 470
    with sqlite3.connect(scheduler_paths["db_path"]) as conn:
        conn.execute(
            "UPDATE scheduler_usage_publication_receipts SET payload = ? WHERE action = 'publish'",
            (payload,),
        )
        conn.commit()
    _checkpoint(scheduler_paths["db_path"])
    withdrawn = _apply(scheduler_paths, preview.proposal_digest)
    assert withdrawn.published is False
    assert "withdrawn" in withdrawn.diagnostics
    assert withdrawn.corrected_known_total == 210
    versions = _job_evidence(scheduler_paths["db_path"])[2]
    assert versions == 1


def _sqlite_only_paths(paths: dict[str, Path], tmp_path: Path) -> dict[str, Path]:
    return {"db_path": paths["db_path"], "artifact_root": tmp_path / "unavailable-artifacts"}


def _cursor_observation(database: Path) -> sqlite3.Row:
    with sqlite3.connect(database) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            """
            SELECT * FROM scheduler_usage_observations
            WHERE provider = 'cursor'
            """
        ).fetchone()
    assert row is not None
    return row


def _enrich_cursor_reasoning(database: Path, reasoning: int = 2) -> None:
    store = SqliteSchedulerStore(database)
    with store.begin_immediate() as conn:
        row = conn.execute(
            """
            SELECT * FROM scheduler_usage_observations
            WHERE provider = 'cursor'
            """
        ).fetchone()
        assert row is not None
        native_payload = json.loads(str(row["native_payload"]))
        native_payload["reasoning_tokens"] = reasoning
        native, normalized = normalize_cursor_usage(native_payload)
        counters = UsageObservationCountersV1(
            observation_id=str(row["observation_id"]),
            availability=cast(Literal["known", "partial"], str(row["availability"])),
            capture_complete=bool(int(row["capture_complete"])),
            native=native,
            normalized=normalized,
        )
        offsets = json.loads(str(row["source_event_offsets"]))
        write = _ObservationWrite(
            counters=counters,
            logical_attempt_id=str(row["logical_attempt_id"]),
            run_id=str(row["run_id"]),
            provider="cursor",
            role=cast(Literal["implementer", "reviewer"], str(row["role"])),
            stage=cast(Literal["initial", "correction", "review"], str(row["stage"])),
            native_key=str(row["native_key"]),
            publisher_attempt_id=str(row["publisher_attempt_id"]),
            source_dispatch_id=str(row["source_dispatch_id"]),
            source_relative_path=str(row["source_relative_path"]),
            source_digest=str(row["source_digest"]),
            source_format=str(row["source_format"]),
            source_event_ordinal=int(row["source_event_ordinal"]),
            source_event_offsets=tuple(offsets),
            import_origin=cast(Literal["ingestion", "reconciliation"], str(row["import_origin"])),
            completion_fence_id=(
                None if row["completion_fence_id"] is None else str(row["completion_fence_id"])
            ),
            binding_kind=cast(
                Literal["completion_envelope", "ledger_attempt"], str(row["binding_kind"])
            ),
            binding_sha256=str(row["binding_sha256"]),
        )
        result = _merge_observation(
            store,
            conn,
            write,
            now_text=datetime(2026, 12, 27, 12, tzinfo=UTC).isoformat().replace("+00:00", "Z"),
        )
    assert result == "enriched"
    _checkpoint(database)
    stored = _cursor_observation(database)
    native_stored = json.loads(str(stored["native_payload"]))
    normalized_stored = json.loads(str(stored["normalized_payload"]))
    assert native_stored["reasoning_tokens"] == reasoning
    assert normalized_stored["reasoning_output"] == reasoning
    assert native_stored["total_tokens"] == 23
    assert stored["source_digest"] == row["source_digest"]
    assert stored["observation_id"] == row["observation_id"]


def _publication_state(database: Path) -> tuple[object, ...]:
    with sqlite3.connect(database) as conn:
        active = conn.execute(
            "SELECT revision_id, generation FROM scheduler_usage_publication_active"
        ).fetchone()
        jobs = conn.execute(
            """
            SELECT job_id, status, writer_token, diagnostic_codes
            FROM scheduler_usage_recalculate_jobs
            ORDER BY created_at
            """
        ).fetchall()
        items = conn.execute("SELECT COUNT(*) FROM scheduler_usage_publication_items").fetchone()[0]
        receipts = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_receipts"
        ).fetchone()[0]
        versions = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_versions"
        ).fetchone()[0]
    return active, jobs, items, receipts, versions


def _assert_public_preview_shape(preview) -> None:
    dumped = preview.model_dump(mode="json")
    assert dumped["attempts"]
    for attempt in dumped["attempts"]:
        assert "corrected_native" not in attempt
        assert "corrected_normalized" not in attempt
        assert "session_key" not in attempt


def _assert_mixed_sqlite_reads(run_id: str, paths: dict[str, Path]) -> None:
    report = scheduler_usage(run_id, **paths)
    assert report.direct.known_total_tokens == 53
    assert report.direct.coverage == "complete"
    assert report.recovery_lineage.known_total_tokens == 53
    cursor = next(item for item in report.direct.breakdowns if item.provider == "cursor")
    review = next(item for item in report.direct.breakdowns if item.provider == "codex")
    assert cursor.native_categories["input_tokens"].known_total == 10
    assert cursor.categories["cache_read"].known_total == 4
    assert cursor.categories["cache_write"].known_total == 3
    assert cursor.categories["input_total"].known_total == 17
    assert cursor.categories["reasoning_output"].known_total == 2
    assert review.categories["reasoning_output"].known_total == 3
    inspect = IntegrationRunReadService(
        SqliteSchedulerStore.open_readonly(paths["db_path"]),
        artifact_root=paths["artifact_root"],
    ).inspect_run(run_id)
    assert inspect.token_usage is not None
    assert inspect.token_usage.direct.known_total_tokens == 53
    total, coverage, _rows = _dashboard_total(paths, run_id)
    assert total == 53
    assert coverage == "complete"
    with sqlite3.connect(paths["db_path"]) as conn:
        conn.row_factory = sqlite3.Row
        items = conn.execute(
            "SELECT contribution_payload, provider FROM scheduler_usage_publication_items"
        ).fetchall()
    leaves = 0
    saw_cursor = False
    for row in items:
        if row["contribution_payload"] is None:
            continue
        contribution = PublishedUsageContribution.model_validate_json(row["contribution_payload"])
        parts = flow_leaves(contribution.provider, contribution.normalized)
        assert parts is not None
        leaves += sum(value for _name, value in parts)
        if contribution.provider == "cursor":
            saw_cursor = True
            assert contribution.native.input_tokens == 10
            assert contribution.native.reasoning_tokens == 2
            assert contribution.normalized.input_uncached == 10
            assert contribution.normalized.input_total == 17
            assert contribution.normalized.reasoning_output == 2
            assert contribution.normalized.total_tokens == 23
    assert saw_cursor is True
    assert leaves == 53


def _ready_unknown_reasoning_preview(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> tuple[str, dict[str, Path], object]:
    run_id, built = _build_mixed_vector(
        git_repo,
        isolated_xdg,
        fake_clis,
        monkeypatch,
        tmp_path,
        cursor_usage=_CURSOR_UNKNOWN_REASONING,
    )
    paths = _sqlite_only_paths(built, tmp_path)
    stored = _cursor_observation(paths["db_path"])
    native = json.loads(str(stored["native_payload"]))
    normalized = json.loads(str(stored["normalized_payload"]))
    assert native.get("reasoning_tokens") is None
    assert normalized.get("reasoning_output") is None
    assert native["total_tokens"] == 23
    preview = _preview(paths, batch_size=100)
    paged = _preview(paths, batch_size=1)
    assert preview.fit_to_publish is True
    assert preview.summary.corrected_known_total == 53
    assert preview.input_digest == paged.input_digest
    assert preview.proposal_digest == paged.proposal_digest
    _assert_public_preview_shape(preview)
    return run_id, paths, preview


def test_f18_reasoning_enrichment_invalidates_approval_before_apply(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_id, paths, preview = _ready_unknown_reasoning_preview(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
    )
    before = _publication_state(paths["db_path"])
    _enrich_cursor_reasoning(paths["db_path"])
    changed = _preview(paths, batch_size=100)
    assert changed.summary.corrected_known_total == 53
    assert changed.input_digest != preview.input_digest
    assert changed.proposal_digest != preview.proposal_digest
    _assert_public_preview_shape(changed)
    with pytest.raises(SchedulerEngineError, match="digest|proposal"):
        _apply(paths, preview.proposal_digest)
    _checkpoint(paths["db_path"])
    assert _publication_state(paths["db_path"]) == before
    published = _apply(paths, changed.proposal_digest)
    assert published.published is True
    _assert_mixed_sqlite_reads(run_id, paths)


def test_f18_reasoning_enrichment_conflicts_interrupted_job(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_id, paths, preview = _ready_unknown_reasoning_preview(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
    )
    with pytest.raises(UsageRecalculateBarrier, match="after_batch_commit"):
        _apply(paths, preview.proposal_digest, batch_size=1, barrier="after_batch_commit")
    _checkpoint(paths["db_path"])
    with sqlite3.connect(paths["db_path"]) as conn:
        job_id, status, token = conn.execute(
            "SELECT job_id, status, writer_token FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
        public = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        candidates = conn.execute(
            """
            SELECT attempt_id, status FROM scheduler_usage_recalculate_items
            WHERE job_id = ? ORDER BY ordinal
            """,
            (job_id,),
        ).fetchall()
    assert status in {"running", "stopped"}
    assert token is None
    assert public is None
    assert any(item[1] == "candidate" for item in candidates)
    _enrich_cursor_reasoning(paths["db_path"])
    changed = _preview(paths, batch_size=100)
    assert changed.summary.corrected_known_total == 53
    assert changed.proposal_digest != preview.proposal_digest
    with pytest.raises(SchedulerEngineError, match="digest|proposal|source"):
        _apply(paths, preview.proposal_digest, batch_size=1)
    with sqlite3.connect(paths["db_path"]) as conn:
        status, codes, token = conn.execute(
            """
            SELECT status, diagnostic_codes, writer_token
            FROM scheduler_usage_recalculate_jobs WHERE job_id = ?
            """,
            (job_id,),
        ).fetchone()
        public = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        receipts = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_receipts"
        ).fetchone()[0]
    assert status == "conflict"
    assert token is None
    assert public is None
    assert receipts == 0
    assert "proposal_changed" in codes or "source_changed" in codes
    _checkpoint(paths["db_path"])
    with pytest.raises(SchedulerEngineError, match="proposal|source|conflict"):
        _resume(paths, job_id, batch_size=1)
    with pytest.raises(SchedulerEngineError, match="digest|proposal|source|conflict"):
        _apply(paths, preview.proposal_digest, batch_size=1)
    fresh = _preview(paths, batch_size=100)
    assert fresh.summary.corrected_known_total == 53
    assert fresh.proposal_digest != preview.proposal_digest
    assert fresh.proposal_digest != changed.proposal_digest
    published = _apply(paths, fresh.proposal_digest)
    assert published.published is True
    _assert_mixed_sqlite_reads(run_id, paths)


def test_f18_reasoning_enrichment_at_activation_rejects_stale_records(
    git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
) -> None:
    run_id, paths, preview = _ready_unknown_reasoning_preview(
        git_repo, isolated_xdg, fake_clis, monkeypatch, tmp_path
    )
    paused, release = _pause_barrier(monkeypatch, "before_activate")
    errors: list[BaseException] = []

    def writer() -> None:
        try:
            _apply(paths, preview.proposal_digest)
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=writer)
    worker.start()
    assert paused.wait(timeout=30)
    _enrich_cursor_reasoning(paths["db_path"])
    locked = _preview(paths, batch_size=100)
    assert locked.summary.corrected_known_total == 53
    assert locked.proposal_digest != preview.proposal_digest
    stored = _cursor_observation(paths["db_path"])
    assert json.loads(str(stored["normalized_payload"]))["reasoning_output"] == 2
    release.set()
    worker.join(timeout=30)
    assert errors
    assert isinstance(errors[0], SchedulerEngineError)
    _checkpoint(paths["db_path"])
    with sqlite3.connect(paths["db_path"]) as conn:
        public = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        status, token = conn.execute(
            "SELECT status, writer_token FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
        receipts = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_receipts"
        ).fetchone()[0]
        items = conn.execute("SELECT COUNT(*) FROM scheduler_usage_publication_items").fetchone()[0]
    assert public is None
    assert status == "conflict"
    assert token is None
    assert receipts == 0
    assert items == 0
    stored = _cursor_observation(paths["db_path"])
    assert json.loads(str(stored["normalized_payload"]))["reasoning_output"] == 2
    fresh = _preview(paths, batch_size=100)
    published = _apply(paths, fresh.proposal_digest)
    assert published.published is True
    with sqlite3.connect(paths["db_path"]) as conn:
        receipts = conn.execute(
            "SELECT COUNT(*) FROM scheduler_usage_publication_receipts WHERE action = 'publish'"
        ).fetchone()[0]
    assert receipts == 1
    _assert_mixed_sqlite_reads(run_id, paths)
