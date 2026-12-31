"""P-05 isolated SQLite restore of in-progress and published recalculation."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
from contextlib import suppress
from datetime import datetime, timedelta
from pathlib import Path

import yaml
from tests.integration.test_phase30_1_usage_ingestion import scheduler_paths as scheduler_paths
from tests.integration.test_phase30_3_database_only_restore import _phase, _sequence_tick
from tests.integration.test_phase30_3_installed_statistics import (
    _backup,
    _build,
    _install,
    _one,
)
from tests.integration.test_phase31_4_publication import (
    _apply,
    _authority_digest,
    _build_historical_example,
    _preview_digest,
)
from tests.support.phase30_3_restore_snapshot import (
    conceal_external_roots,
    recorded_external_roots,
    reveal_roots,
)

from ai_dev_loop.dashboard.adapters.token_usage_read import token_usage_queries
from ai_dev_loop.dashboard.domain.filters import DashboardFilters
from ai_dev_loop.integration_api.run_service import IntegrationRunReadService
from ai_dev_loop.scheduler.application.sequence_prepare import (
    SequencePrepareOptions,
    prepare_sequence,
)
from ai_dev_loop.scheduler.application.sequence_start import start_sequence
from ai_dev_loop.scheduler.application.token_usage_query import (
    scheduler_sequence_usage,
    scheduler_usage,
)
from ai_dev_loop.scheduler.application.usage_publication import UsageRecalculateBarrier
from ai_dev_loop.scheduler.application.usage_recalculate import (
    parse_usage_recalculate_request,
    run_usage_recalculate,
)
from ai_dev_loop.scheduler.domain.sequence import AwaitingFinalizationSequenceState
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SCHEMA_VERSION, SqliteSchedulerStore

_REPOSITORY = Path(__file__).resolve().parents[2]
_HISTORICAL_CATEGORIES = {
    "input_total": 366,
    "input_uncached": 241,
    "cache_read": 125,
    "output_total": 104,
}
_CORRECTED_CATEGORIES = {
    "input_total": 161,
    "input_uncached": 109,
    "cache_read": 52,
    "output_total": 49,
}
_SEQUENCE_PHASE_CATEGORIES = {
    "input_total": 12,
    "input_uncached": 12,
    "cache_read": 0,
    "output_total": 3,
}


def test_p05_restore_incomplete_and_published_sqlite_only(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    authority = _authority_digest(scheduler_paths["db_path"])
    digest = _preview_digest(scheduler_paths)
    with suppress(UsageRecalculateBarrier):
        _apply(scheduler_paths, digest, batch_size=1, barrier="after_batch_commit")
    incomplete = tmp_path / "incomplete.sqlite3"
    _backup(scheduler_paths["db_path"], incomplete)
    published = run_usage_recalculate(
        parse_usage_recalculate_request(
            all_runs=False,
            check=False,
            resume_job_id=_incomplete_job(scheduler_paths["db_path"]),
            batch_size=1,
            max_attempts=100000,
        ),
        db_path=scheduler_paths["db_path"],
        artifact_root=scheduler_paths["artifact_root"],
    )
    assert published.published is True
    assert _authority_digest(scheduler_paths["db_path"]) == authority
    published_backup = tmp_path / "published.sqlite3"
    _backup(scheduler_paths["db_path"], published_backup)

    restored_incomplete = tmp_path / "restore-incomplete"
    restored_incomplete.mkdir()
    shutil.copy2(incomplete, restored_incomplete / "engine.sqlite3")
    readonly = SqliteSchedulerStore.open_readonly(restored_incomplete / "engine.sqlite3")
    with readonly.begin_read() as conn:
        active = conn.execute(
            "SELECT revision_id FROM scheduler_usage_publication_active"
        ).fetchone()[0]
        jobs = conn.execute("SELECT status FROM scheduler_usage_recalculate_jobs").fetchone()
    assert active is None
    assert jobs is not None
    before = (restored_incomplete / "engine.sqlite3").read_bytes()
    report = scheduler_usage(
        successor,
        db_path=restored_incomplete / "engine.sqlite3",
        artifact_root=restored_incomplete / "missing-artifacts",
    )
    assert report.recovery_lineage.known_total_tokens == 470
    assert report.direct.known_total_tokens == 210
    assert report.direct.coverage == "partial"
    assert report.recovery_lineage.coverage == "partial"
    assert (restored_incomplete / "engine.sqlite3").read_bytes() == before
    _assert_public_restore(
        successor,
        restored_incomplete / "engine.sqlite3",
        restored_incomplete / "missing-artifacts",
        expected_lineage=470,
        expected_direct=210,
        expected_coverage="partial",
        expected_categories=_HISTORICAL_CATEGORIES,
        expected_models=("gpt-5.5", "gpt-5.6-sol"),
    )

    restored = tmp_path / "restore-published"
    restored.mkdir()
    shutil.copy2(published_backup, restored / "engine.sqlite3")
    published_report = scheduler_usage(
        successor,
        db_path=restored / "engine.sqlite3",
        artifact_root=restored / "missing-artifacts",
    )
    assert published_report.recovery_lineage.known_total_tokens == 210
    assert published_report.direct.known_total_tokens == 50
    live = scheduler_usage(successor, **scheduler_paths)
    assert live.recovery_lineage.known_total_tokens == 210
    assert live.direct.known_total_tokens == 50
    _assert_public_restore(
        successor,
        restored / "engine.sqlite3",
        restored / "missing-artifacts",
        expected_lineage=210,
        expected_direct=50,
        expected_coverage="partial",
        expected_categories=_CORRECTED_CATEGORIES,
        expected_models=("gpt-5.5", "gpt-5.6-sol"),
    )

    distribution = tmp_path / "dist"
    distribution.mkdir()
    _build(distribution)
    wheel = _one(distribution, "ai_dev_loop-*.whl")
    interpreter = shutil.which("python3.11") or sys.executable
    venv = tmp_path / "venv"
    venv_python = _install(wheel, venv, interpreter)
    unavailable = recorded_external_roots(scheduler_paths["db_path"])
    unavailable.append(scheduler_paths["artifact_root"])
    concealed, moved = conceal_external_roots(unavailable, checkout=_REPOSITORY)
    try:
        unfinished_payload = _installed_reads(
            venv_python,
            tmp_path / "unfinished-home",
            tmp_path,
            incomplete,
            successor,
            expected_lineage=470,
            expected_direct=210,
            expected_coverage="partial",
            expected_categories=_HISTORICAL_CATEGORIES,
            expected_models=("gpt-5.5", "gpt-5.6-sol"),
        )
        published_payload = _installed_reads(
            venv_python,
            tmp_path / "published-home",
            tmp_path,
            published_backup,
            successor,
            expected_lineage=210,
            expected_direct=50,
            expected_coverage="partial",
            expected_categories=_CORRECTED_CATEGORIES,
            expected_models=("gpt-5.5", "gpt-5.6-sol"),
        )
    finally:
        reveal_roots(moved)
    assert unfinished_payload["lineage"] == 470
    assert unfinished_payload["direct"] == 210
    assert published_payload["lineage"] == 210
    assert published_payload["direct"] == 50
    assert published_payload["schema_version"] == 24
    assert published_payload["cli_lineage"] == 210
    assert unfinished_payload["cli_lineage"] == 470
    assert published_payload["cli_direct"] == 50
    assert unfinished_payload["cli_direct"] == 210
    assert published_payload["dashboard"] == 50
    assert unfinished_payload["dashboard"] == 210
    assert published_payload["categories"] == _CORRECTED_CATEGORIES
    assert unfinished_payload["categories"] == _HISTORICAL_CATEGORIES
    assert published_payload["coverage"] == "partial"
    assert unfinished_payload["coverage"] == "partial"
    assert published_payload["dashboard_coverage"] == "partial"
    assert unfinished_payload["dashboard_coverage"] == "partial"
    assert published_payload["models"] == ["gpt-5.5", "gpt-5.6-sol"]
    assert unfinished_payload["models"] == ["gpt-5.5", "gpt-5.6-sol"]
    assert SCHEMA_VERSION == 24
    newer = tmp_path / "newer.sqlite3"
    shutil.copy2(published_backup, newer)
    with sqlite3.connect(newer) as conn:
        conn.execute("PRAGMA user_version = 25")
    try:
        SqliteSchedulerStore.open_readonly(newer)
        raise AssertionError("newer schema must be rejected")
    except Exception as exc:
        assert "newer" in str(exc) or "schema" in str(exc).lower()
    restored_bytes = (restored / "engine.sqlite3").read_bytes()
    again = scheduler_usage(
        successor,
        db_path=restored / "engine.sqlite3",
        artifact_root=restored / "missing-artifacts",
    )
    assert again.recovery_lineage.known_total_tokens == 210
    assert (restored / "engine.sqlite3").read_bytes() == restored_bytes
    inspect = IntegrationRunReadService(
        SqliteSchedulerStore.open_readonly(restored / "engine.sqlite3"),
        artifact_root=restored / "missing-artifacts",
    ).inspect_run(successor)
    assert inspect.token_usage is not None
    assert inspect.token_usage.recovery_lineage.known_total_tokens == 210
    assert inspect.token_usage.direct.coverage == published_report.direct.coverage

    monkeypatch.delenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", raising=False)
    monkeypatch.setenv("FAKE_CODEX_REVIEW_MODE", "no_findings")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SESSION_ID", "019def00-0000-0000-0000-00000000aa01")
    monkeypatch.setenv("FAKE_CODEX_REVIEWER_SESSION_ID", "019def00-0000-0000-0000-00000000bb01")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON",
        json.dumps(
            [{"input_tokens": 8, "cached_input_tokens": 0, "output_tokens": 2, "total_tokens": 10}]
        ),
    )
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps(
            [{"input_tokens": 4, "cached_input_tokens": 0, "output_tokens": 1, "total_tokens": 5}]
        ),
    )
    for counter in tmp_path.glob("codex_*_counter.txt"):
        counter.write_text("0", encoding="utf-8")
    sequence_repo = tmp_path / "sequence-repo"
    sequence_repo.mkdir()
    subprocess.run(["git", "init"], cwd=sequence_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=sequence_repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=sequence_repo,
        check=True,
        capture_output=True,
    )
    from tests.conftest import FIXTURE_REPO

    for relative in (
        "ai_dev_loop.yaml",
        "docs/plans/sample-plan.md",
        "docs/plans/prompt_sample-plan.txt",
    ):
        destination = sequence_repo / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            (FIXTURE_REPO / relative).read_text(encoding="utf-8"), encoding="utf-8"
        )
    subprocess.run(["git", "add", "."], cwd=sequence_repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "sequence fixture"],
        cwd=sequence_repo,
        check=True,
        capture_output=True,
    )
    sequence_id, phase_ids = _run_restore_sequence(sequence_repo, scheduler_paths, monkeypatch)
    for phase_id in phase_ids:
        phase_report = scheduler_usage(phase_id, **scheduler_paths)
        assert phase_report.direct.known_total_tokens == 15
        assert phase_report.recovery_lineage.known_total_tokens == 15
        assert phase_report.direct.coverage == "complete"
    live_sequence = scheduler_sequence_usage(sequence_id, **scheduler_paths)
    assert live_sequence.sequence.known_total_tokens == 30
    sequence_preview = _preview_digest(scheduler_paths)
    _apply(scheduler_paths, sequence_preview)
    sequence_backup = tmp_path / "sequence.sqlite3"
    _backup(scheduler_paths["db_path"], sequence_backup)
    concealed, moved = conceal_external_roots(unavailable, checkout=_REPOSITORY)
    try:
        sequence_payload = _installed_reads(
            venv_python,
            tmp_path / "sequence-home",
            tmp_path,
            sequence_backup,
            phase_ids[0],
            expected_lineage=15,
            expected_direct=15,
            expected_coverage="complete",
            expected_categories=_SEQUENCE_PHASE_CATEGORIES,
            expected_models=("gpt-5.6-sol",),
            sequence_id=sequence_id,
        )
        phase_two_payload = _installed_reads(
            venv_python,
            tmp_path / "sequence-phase-two-home",
            tmp_path,
            sequence_backup,
            phase_ids[1],
            expected_lineage=15,
            expected_direct=15,
            expected_coverage="complete",
            expected_categories=_SEQUENCE_PHASE_CATEGORIES,
            expected_models=("gpt-5.6-sol",),
            sequence_id=sequence_id,
        )
    finally:
        reveal_roots(moved)
    assert sequence_payload["sequence"] == 30
    assert phase_two_payload["sequence"] == 30
    assert phase_two_payload["direct"] == 15
    assert phase_two_payload["lineage"] == 15


def _category_totals(report) -> dict[str, int | None]:
    totals: dict[str, int | None] = {
        "input_total": 0,
        "input_uncached": 0,
        "cache_read": 0,
        "output_total": 0,
    }
    for breakdown in report.recovery_lineage.breakdowns:
        for name in totals:
            aggregate = breakdown.categories.get(name)
            if aggregate is None or aggregate.known_total is None:
                continue
            current = totals[name]
            totals[name] = (0 if current is None else current) + aggregate.known_total
    return totals


def _assert_public_restore(
    run_id: str,
    database: Path,
    artifacts: Path,
    *,
    expected_lineage: int,
    expected_direct: int,
    expected_coverage: str,
    expected_categories: dict[str, int],
    expected_models: tuple[str, ...],
) -> None:
    before = database.read_bytes()
    report = scheduler_usage(run_id, db_path=database, artifact_root=artifacts)
    assert report.recovery_lineage.known_total_tokens == expected_lineage
    assert report.direct.known_total_tokens == expected_direct
    assert report.direct.coverage == expected_coverage
    assert _category_totals(report) == expected_categories
    inspect = IntegrationRunReadService(
        SqliteSchedulerStore.open_readonly(database),
        artifact_root=artifacts,
    ).inspect_run(run_id)
    assert inspect.token_usage is not None
    assert inspect.token_usage.recovery_lineage.known_total_tokens == expected_lineage
    assert inspect.token_usage.direct.known_total_tokens == expected_direct
    assert inspect.token_usage.direct.coverage == expected_coverage
    with sqlite3.connect(database) as conn:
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
    dashboard = token_usage_queries(db_path=database, artifact_root=artifacts).query(
        filters, run_id
    )
    assert dashboard.source.known_total_tokens == expected_direct
    assert dashboard.source.coverage == expected_coverage
    assert report.recovery_lineage.coverage == expected_coverage
    models = tuple(sorted({row.configured_model for row in dashboard.rows if row.configured_model}))
    assert models == expected_models
    if expected_lineage == 210:
        assert report.recovery_lineage.known_total_tokens == 100 + 60 + 50
    assert database.read_bytes() == before


def _installed_reads(
    venv_python: Path,
    home: Path,
    cwd: Path,
    backup: Path,
    run_id: str,
    *,
    expected_lineage: int | None,
    expected_direct: int,
    expected_coverage: str,
    expected_categories: dict[str, int],
    expected_models: tuple[str, ...],
    sequence_id: str | None = None,
) -> dict[str, object]:
    state_home = home / "state"
    database = state_home / "ai_dev_loop" / "engine.sqlite3"
    database.parent.mkdir(parents=True)
    shutil.copyfile(backup, database)
    before = database.read_bytes()
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(home),
            "XDG_STATE_HOME": str(state_home),
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_CACHE_HOME": str(home / "cache"),
            "PYTHONNOUSERSITE": "1",
        }
    )
    for key in list(env):
        if key.startswith(("FAKE_", "CURSOR_", "PYTHONPATH")):
            env.pop(key, None)
    cli = subprocess.run(
        [
            str(venv_python.parent / "ai_dev_loop"),
            "scheduler",
            "usage",
            run_id,
            "--output",
            "json",
        ],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    payload = json.loads(cli.stdout)
    reader = subprocess.run(
        [
            str(venv_python),
            "-c",
            (
                "import json;"
                "from datetime import datetime, timedelta;"
                "from pathlib import Path;"
                "import os, sqlite3;"
                "from ai_dev_loop.scheduler.application.token_usage_query import scheduler_sequence_usage, scheduler_usage;"
                "from ai_dev_loop.scheduler.infrastructure.sqlite_store import SCHEMA_VERSION, SqliteSchedulerStore;"
                "from ai_dev_loop.integration_api.run_service import IntegrationRunReadService;"
                "from ai_dev_loop.dashboard.adapters.token_usage_read import token_usage_queries;"
                "from ai_dev_loop.dashboard.domain.filters import DashboardFilters;"
                f"run_id = {run_id!r};"
                "db = Path(os.environ['XDG_STATE_HOME']) / 'ai_dev_loop' / 'engine.sqlite3';"
                "report = scheduler_usage(run_id);"
                "inspect = IntegrationRunReadService(SqliteSchedulerStore.open_readonly(db), artifact_root=db.parent / 'missing').inspect_run(run_id);"
                "conn = sqlite3.connect(db);"
                'start = conn.execute("SELECT MIN(launch_requested_at) FROM scheduler_attempts WHERE launch_requested_at IS NOT NULL").fetchone()[0];'
                "conn.close();"
                "moment = datetime.fromisoformat(str(start).replace('Z', '+00:00'));"
                "filters = DashboardFilters.parse(from_value=(moment - timedelta(minutes=1)).strftime('%Y-%m-%dT%H:%M:%SZ'), to_value=(moment + timedelta(days=1)).strftime('%Y-%m-%dT%H:%M:%SZ'), time_zone='UTC');"
                "dashboard = token_usage_queries(db_path=db, artifact_root=db.parent / 'missing').query(filters, run_id);"
                "print(json.dumps({"
                "'direct': report.direct.known_total_tokens,"
                "'lineage': report.recovery_lineage.known_total_tokens,"
                "'coverage': report.direct.coverage,"
                "'inspect': inspect.token_usage.recovery_lineage.known_total_tokens,"
                "'schema_version': SCHEMA_VERSION,"
                "'dashboard': dashboard.source.known_total_tokens,"
                "'dashboard_coverage': dashboard.source.coverage,"
                "'categories': {"
                "name: sum((breakdown.categories[name].known_total or 0) for breakdown in report.recovery_lineage.breakdowns if name in breakdown.categories)"
                " for name in ('input_total', 'input_uncached', 'cache_read', 'output_total')"
                "},"
                "'models': sorted({row.configured_model for row in dashboard.rows if row.configured_model}),"
                + (
                    ""
                    if sequence_id is None
                    else f"'sequence': scheduler_sequence_usage({sequence_id!r}).sequence.known_total_tokens,"
                )
                + "}))"
            ),
        ],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    installed = json.loads(reader.stdout)
    assert payload["recovery_lineage"]["known_total_tokens"] == expected_lineage
    assert payload["direct"]["known_total_tokens"] == expected_direct
    assert payload["direct"]["coverage"] == expected_coverage
    assert installed["lineage"] == expected_lineage
    assert installed["direct"] == expected_direct
    assert installed["inspect"] == expected_lineage
    assert installed["coverage"] == expected_coverage
    assert installed["dashboard"] == expected_direct
    assert installed["categories"] == expected_categories
    assert installed["models"] == list(expected_models)
    assert database.read_bytes() == before
    installed["cli_lineage"] = payload["recovery_lineage"]["known_total_tokens"]
    installed["cli_direct"] = payload["direct"]["known_total_tokens"]
    return installed


def _run_restore_sequence(
    repo: Path, paths: dict[str, Path], monkeypatch
) -> tuple[str, tuple[str, str]]:
    manifest = repo / "restore-sequence.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "schema_version": 3,
                "name": "restore sequence",
                "short_name": "Restore sequence",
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
            repo_path=repo,
            manifest_path=manifest,
            db_path=paths["db_path"],
            artifact_root=paths["artifact_root"],
        )
    )
    start_sequence(prepared.sequence_id, db_path=paths["db_path"])
    tick = _sequence_tick(repo, paths)
    state = None
    for _ in range(240):
        with tick.store.begin_read() as conn:
            current = tick.store.load_validated_sequence_state(conn, prepared.sequence_id)
        ordinal = getattr(current, "current_ordinal", 1) or 1
        monkeypatch.setenv(
            "FAKE_CODEX_IMPLEMENTER_SESSION_ID",
            f"019def00-0000-0000-0000-{int(ordinal):012x}",
        )
        monkeypatch.setenv(
            "FAKE_CODEX_REVIEWER_SESSION_ID",
            f"019def00-0000-0000-0001-{int(ordinal):012x}",
        )
        monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", f"restore-phase-{ordinal}.txt")
        tick.run_once()
        with tick.store.begin_read() as conn:
            state = tick.store.load_validated_sequence_state(conn, prepared.sequence_id)
        if isinstance(state, AwaitingFinalizationSequenceState):
            break
    assert isinstance(state, AwaitingFinalizationSequenceState)
    phase_ids = tuple(entry.run_id for entry in state.materialized_entries)
    assert len(phase_ids) == 2
    return prepared.sequence_id, (phase_ids[0], phase_ids[1])


def _incomplete_job(database: Path) -> str:
    with sqlite3.connect(database) as conn:
        return str(
            conn.execute("SELECT job_id FROM scheduler_usage_recalculate_jobs").fetchone()[0]
        )


def test_f14_isolated_rehearsal_leaves_default_root_unchanged(
    git_repo, scheduler_paths, monkeypatch, tmp_path
) -> None:
    successor = _build_historical_example(git_repo, scheduler_paths, monkeypatch)
    default_root = tmp_path / "default-root"
    rehearsal_root = tmp_path / "rehearsal-root"
    for root in (default_root, rehearsal_root):
        state = root / "state" / "ai_dev_loop"
        state.mkdir(parents=True)
        shutil.copy2(scheduler_paths["db_path"], state / "engine.sqlite3")
        shutil.copytree(scheduler_paths["artifact_root"], state / "artifacts")
    default_db = default_root / "state" / "ai_dev_loop" / "engine.sqlite3"
    rehearsal_db = rehearsal_root / "state" / "ai_dev_loop" / "engine.sqlite3"
    default_before = default_db.read_bytes()
    env = os.environ.copy()
    env.update(
        {
            "HOME": str(rehearsal_root / "home"),
            "XDG_STATE_HOME": str(rehearsal_root / "state"),
            "XDG_CONFIG_HOME": str(rehearsal_root / "config"),
            "XDG_CACHE_HOME": str(rehearsal_root / "cache"),
            "PYTHONNOUSERSITE": "1",
        }
    )
    (rehearsal_root / "home").mkdir()
    (rehearsal_root / "config").mkdir()
    (rehearsal_root / "cache").mkdir()
    resolved = subprocess.run(
        [
            sys.executable,
            "-c",
            "from ai_dev_loop.scheduler.infrastructure.paths import default_engine_db_path;"
            "print(default_engine_db_path())",
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert Path(resolved.stdout.strip()) == rehearsal_db
    cli = shutil.which("ai_dev_loop")
    assert cli is not None
    check = subprocess.run(
        [cli, "scheduler", "usage-recalculate", "--all", "--check", "--output", "json"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    digest = json.loads(check.stdout)["proposal_digest"]
    applied = subprocess.run(
        [
            cli,
            "scheduler",
            "usage-recalculate",
            "--all",
            "--apply",
            "--expected-digest",
            digest,
            "--output",
            "json",
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    apply_payload = json.loads(applied.stdout)
    interrupted_root = tmp_path / "rehearsal-resume-root"
    interrupted_state = interrupted_root / "state" / "ai_dev_loop"
    interrupted_state.mkdir(parents=True)
    shutil.copy2(rehearsal_db, interrupted_state / "engine.sqlite3")
    shutil.copytree(
        rehearsal_root / "state" / "ai_dev_loop" / "artifacts",
        interrupted_state / "artifacts",
    )
    with sqlite3.connect(interrupted_state / "engine.sqlite3") as conn:
        conn.execute("DELETE FROM scheduler_usage_publication_items")
        conn.execute("DELETE FROM scheduler_usage_publication_versions")
        conn.execute("DELETE FROM scheduler_usage_publication_receipts")
        conn.execute("DELETE FROM scheduler_usage_recalculate_items")
        conn.execute("DELETE FROM scheduler_usage_recalculate_jobs")
        conn.execute(
            """
            UPDATE scheduler_usage_publication_active
            SET revision_id = NULL, previous_revision_id = NULL, generation = 0
            """
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    resume_paths = {
        "db_path": interrupted_state / "engine.sqlite3",
        "artifact_root": interrupted_state / "artifacts",
    }
    resume_digest = _preview_digest(resume_paths)
    with suppress(UsageRecalculateBarrier):
        _apply(resume_paths, resume_digest, batch_size=1, barrier="after_batch_commit")
    with sqlite3.connect(resume_paths["db_path"]) as conn:
        resume_job = conn.execute(
            "SELECT job_id, batch_size, max_attempts FROM scheduler_usage_recalculate_jobs"
        ).fetchone()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    resume_env = env.copy()
    resume_env["HOME"] = str(interrupted_root / "home")
    resume_env["XDG_STATE_HOME"] = str(interrupted_root / "state")
    resume_env["XDG_CONFIG_HOME"] = str(interrupted_root / "config")
    resume_env["XDG_CACHE_HOME"] = str(interrupted_root / "cache")
    (interrupted_root / "home").mkdir()
    (interrupted_root / "config").mkdir()
    (interrupted_root / "cache").mkdir()
    resumed = subprocess.run(
        [
            cli,
            "scheduler",
            "usage-recalculate",
            "--resume",
            resume_job[0],
            "--batch-size",
            str(resume_job[1]),
            "--max-attempts",
            str(resume_job[2]),
            "--output",
            "json",
        ],
        env=resume_env,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert json.loads(resumed.stdout)["published"] is True
    usage = subprocess.run(
        [cli, "scheduler", "usage", successor, "--output", "json"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert json.loads(usage.stdout)["recovery_lineage"]["known_total_tokens"] == 210
    reverted = subprocess.run(
        [
            cli,
            "scheduler",
            "usage-recalculate",
            "--revert",
            apply_payload["revision_id"],
            "--expected-digest",
            digest,
            "--output",
            "json",
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert json.loads(reverted.stdout)["published"] is False
    assert default_db.read_bytes() == default_before
    default_usage = scheduler_usage(
        successor,
        db_path=default_db,
        artifact_root=default_root / "state" / "ai_dev_loop" / "artifacts",
    )
    assert default_usage.recovery_lineage.known_total_tokens == 470
    rehearsal_usage = scheduler_usage(
        successor,
        db_path=rehearsal_db,
        artifact_root=rehearsal_root / "state" / "ai_dev_loop" / "artifacts",
    )
    assert rehearsal_usage.recovery_lineage.known_total_tokens == 470
    del git_repo, monkeypatch
