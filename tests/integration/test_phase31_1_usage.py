"""D-01..04: fake exec processes, authenticated attempts and public SQLite reads."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tarfile
from datetime import UTC, datetime

import pytest
from tests.integration.test_phase29_1_token_queries import _window
from tests.integration.test_phase30_1_usage_ingestion import _complete_codex
from tests.integration.test_phase30_1_usage_ingestion import scheduler_paths as scheduler_paths
from tests.integration.test_phase30_2_database_statistics import _forbid_sources
from tests.integration.test_phase30_2_usage_backfill import _run as _backfill
from tests.integration.test_phase30_3_database_only_restore import (
    _drive_until_blocked,
    _run_sequence,
)
from tests.unit.scheduler.test_phase27_2_codex_implementer import _run_until, _submit, _tick
from typer.testing import CliRunner

from ai_dev_loop.cli import app
from ai_dev_loop.dashboard.adapters.http import (
    DashboardHttpDispatcher,
    default_http_service_factories,
)
from ai_dev_loop.integration_api.run_service import default_run_read_service
from ai_dev_loop.scheduler.application.contracts import (
    SchedulerEngineError,
    SchedulerEngineErrorKind,
)
from ai_dev_loop.scheduler.application.implementer_timeout_retry import ImplementerRetryService
from ai_dev_loop.scheduler.application.start import start_run
from ai_dev_loop.scheduler.application.token_usage_query import (
    scheduler_sequence_usage,
    scheduler_usage,
)
from ai_dev_loop.scheduler.application.usage_ingestion import (
    UsageIngestionBarrier,
    reconcile_unacknowledged_usage,
    settle_ingested_attempt_usage,
)
from ai_dev_loop.scheduler.infrastructure.protected_artifacts import ProtectedArtifactStore
from ai_dev_loop.scheduler.infrastructure.sqlite_store import SqliteSchedulerStore

NOW = datetime(2026, 10, 14, 12, tzinfo=UTC)
A = dict(
    input_tokens=80,
    output_tokens=20,
    cached_input_tokens=33,
    reasoning_output_tokens=7,
    cache_write_input_tokens=2,
    total_tokens=100,
)
B = dict(
    input_tokens=125,
    output_tokens=35,
    cached_input_tokens=40,
    reasoning_output_tokens=11,
    cache_write_input_tokens=4,
    total_tokens=160,
)
C = dict(
    input_tokens=161,
    output_tokens=49,
    cached_input_tokens=52,
    reasoning_output_tokens=16,
    cache_write_input_tokens=7,
    total_tokens=210,
)


@pytest.mark.parametrize("role", ["implementer", "reviewer"])
def test_d01_d02_d04_successor_uses_previous_outside_filter(
    git_repo, scheduler_paths, monkeypatch, tmp_path, role
):
    paths = scheduler_paths
    impl = role == "implementer"
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "delta.txt")
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_SEQUENCE",
        "success,fail_after_usage,success" if impl else "success,success,fail,success",
    )
    monkeypatch.setenv(
        "FAKE_CODEX_REVIEW_SEQUENCE",
        "findings,no_findings" if impl else "findings,findings,no_findings",
    )
    monkeypatch.setenv(
        "FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON"
        if impl
        else "FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON",
        json.dumps([A, B, C]),
    )
    source = _submit(git_repo, paths)
    start_run(source, db_path=paths["db_path"])
    tick = _tick(git_repo, paths)
    blocked = _drive_until_blocked(tick, source)
    assert blocked.block_reason_kind == "codex_implementer_failure"
    assert scheduler_usage(source, **paths).direct.known_total_tokens == 160
    retry = ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: NOW).retry(
        source, force=True
    )
    successor = retry.run_id
    assert successor != source
    _run_until(tick, successor, "completed", limit=160)
    with tick.store.begin_read() as conn, sqlite3.connect(tmp_path / "restore.db") as restore:
        conn.backup(restore)
        rows = conn.execute(
            """SELECT json_extract(r.payload,'$.contribution.normalized.total_tokens'),b.session_key,a.iteration
          FROM scheduler_attempts a JOIN scheduler_codex_usage_active s USING(attempt_id)
          JOIN scheduler_codex_usage_revisions r USING(revision_id)
          JOIN scheduler_codex_usage_boundaries b ON b.boundary_id=r.boundary_id
          WHERE json_extract(b.payload,'$.role')=? ORDER BY a.rowid""",
            (role,),
        ).fetchall()
        assert [r[0] for r in rows] == [100, 60, 50]
        assert len({r[1] for r in rows}) == 1
        if impl:
            assert rows[1][2] == rows[2][2]
    paths["artifact_root"].rename(tmp_path / "hidden")
    _forbid_sources(monkeypatch)
    restored = {"db_path": tmp_path / "restore.db", "artifact_root": tmp_path / "absent"}
    report = scheduler_usage(successor, **restored)
    assert report.direct.known_total_tokens == 50
    assert report.recovery_lineage.known_total_tokens == 210
    part = next(b for b in report.direct.breakdowns if b.role == role)
    assert part.coverage == "complete"
    assert {
        key: value.known_total
        for key, value in part.native_categories.items()
        if value.known_total is not None
    } == dict(
        input_tokens=36,
        output_tokens=14,
        cached_input_tokens=12,
        cache_write_input_tokens=3,
        reasoning_output_tokens=5,
        total_tokens=50,
    )
    cli = CliRunner().invoke(app, ["scheduler", "usage", successor, "--output", "json"])
    assert cli.exit_code == 0, cli.stderr
    assert json.loads(cli.stdout) == report.model_dump(mode="json")
    inspected = default_run_read_service(**restored).inspect_run(successor)
    assert inspected.token_usage.direct.known_total_tokens == 50
    assert inspected.token_usage.recovery_lineage.known_total_tokens == 210
    start, end = _window(paths["db_path"])
    dispatcher = DashboardHttpDispatcher(default_http_service_factories(**restored))
    args = {"fromUtc": start, "toUtc": end, "timeZone": "UTC"}
    cohort = dispatcher.dispatch("dashboard.token-usage", args)
    assert cohort["source"]["knownTotalTokens"] == 210
    direct = dispatcher.dispatch("dashboard.token-usage", {**args, "runId": successor})
    assert direct["source"]["knownTotalTokens"] == 50
    row = next(r for r in direct["rows"] if r["role"] == role)
    assert row["configuredModel"] == ("gpt-5.5" if impl else "gpt-5.6-sol")
    assert {
        f["name"]: f["knownTotal"] for f in row["flows"] if f["knownTotal"] is not None
    } == dict(input_other=24, cache_read=12, output_other=9, reasoning_output=5)
    api = CliRunner().invoke(
        app,
        [
            "integration",
            "dashboard",
            "token-usage",
            "--from",
            start,
            "--to",
            end,
            "--time-zone",
            "UTC",
            "--run-id",
            successor,
        ],
    )
    assert api.exit_code == 0, api.stderr
    assert json.loads(api.stdout)["data"]["source"]["knownTotalTokens"] == 50
    for private in (
        "019def00-0000-0000-0000-0000000000aa",
        "019def00-0000-0000-0000-0000000000bb",
        rows[0][1],
    ):
        assert private not in cli.stdout + api.stdout + inspected.model_dump_json() + json.dumps(
            cohort
        )


def test_d03_reversed_commit_ack_replay_and_integrity(git_repo, scheduler_paths, monkeypatch):
    paths = scheduler_paths
    run, _ = _complete_codex(
        git_repo,
        paths,
        monkeypatch,
        implementer_usage=[A, [B, B], C],
        review_usage=[A, B, C],
        review_sequence="findings,findings,no_findings",
        implementer_sequence="success,success,success",
    )
    assert scheduler_usage(run, **paths).direct.known_total_tokens == 420
    store = SqliteSchedulerStore(paths["db_path"])
    artifacts = ProtectedArtifactStore(paths["artifact_root"])
    with store.begin_immediate() as conn:
        ids = [
            r[0]
            for r in conn.execute(
                "SELECT attempt_id FROM scheduler_attempts WHERE component='codex_implementer' ORDER BY rowid"
            )
        ]
        for table in (
            "codex_usage_active",
            "codex_usage_revisions",
            "codex_usage_boundaries",
            "usage_observations",
            "usage_attempt_facts",
        ):
            conn.execute("DELETE FROM scheduler_" + table)

    def settle(index):
        with store.begin_immediate() as conn:
            settle_ingested_attempt_usage(store, artifacts, conn, attempt_id=ids[index], now=NOW)

    store.usage_ingestion_barrier = "before_commit"
    with pytest.raises(UsageIngestionBarrier):
        settle(2)
    with store.begin_read() as conn:
        assert (
            conn.execute("SELECT count(*) FROM scheduler_codex_usage_revisions").fetchone()[0] == 0
        )
    store.usage_ingestion_barrier = "before_ack"
    settle(2)
    assert scheduler_usage(run, **paths).direct.known_total_tokens is None
    reconcile_unacknowledged_usage(store, artifacts, now=NOW)
    store.usage_write_fault = "insert_observation"
    settle(1)
    store.usage_write_fault = None
    with store.begin_read() as conn:
        assert store.get_usage_attempt_fact(conn, ids[1])["settlement_status"] == "pending"
    reconcile_unacknowledged_usage(store, artifacts, now=NOW)
    assert scheduler_usage(run, **paths).direct.known_total_tokens == 50
    settle(0)
    settle(1)
    settle(2)
    assert scheduler_usage(run, **paths).direct.known_total_tokens == 210
    with store.begin_immediate() as conn:
        assert (
            conn.execute("SELECT count(*) FROM scheduler_codex_usage_revisions").fetchone()[0] == 5
        )
        assert conn.execute("SELECT count(*) FROM scheduler_codex_usage_active").fetchone()[0] == 3
    # Verify tampering on copies so neither check can mask the other.
    for table, column in (
        ("scheduler_codex_usage_revisions", "payload"),
        ("scheduler_usage_observations", "native_payload"),
    ):
        damaged = paths["db_path"].with_name(f"{table}.sqlite3")
        with store.begin_read() as conn, sqlite3.connect(damaged) as copy:
            conn.backup(copy)
            copy.execute(f"UPDATE {table} SET {column}='{{}}'")
        with pytest.raises(SchedulerEngineError, match="usage statistics"):
            scheduler_usage(run, db_path=damaged, artifact_root=paths["artifact_root"])
    with store.begin_immediate() as conn:
        conn.execute("UPDATE scheduler_usage_observations SET source_digest=?", ("f" * 64,))
    settle(0)
    with store.begin_read() as conn:
        assert store.get_usage_attempt_fact(conn, ids[0])["settlement_status"] == "conflict"
        assert (
            conn.execute("SELECT count(*) FROM scheduler_codex_usage_revisions").fetchone()[0] == 5
        )
    with pytest.raises(SchedulerEngineError, match="usage statistics"):
        scheduler_usage(run, **paths)


@pytest.mark.parametrize(
    ("reuse", "expected"), [(None, 260), ("implementer", 160), ("reviewer", 100), ("both", None)]
)
def test_d03_d04_real_v22_migration_and_mixed_cohort(
    tmp_path, git_repo, scheduler_paths, monkeypatch, reuse, expected
):
    # Run the previous writer in its own temporary checkout. Neither rewinding
    # user_version nor dropping tables could prove old artifact compatibility.
    root = tmp_path / "old"
    root.mkdir()
    with subprocess.Popen(["git", "archive", "61223f8"], stdout=subprocess.PIPE) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as archive:
            archive.extractall(root, filter="data")
        assert proc.wait() == 0
    sandbox = tmp_path / "baseline"
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "tests/integration/test_phase30_1_usage_ingestion.py::test_s02_codex_correction_and_second_review_keep_separate_facts",
            f"--basetemp={sandbox}",
        ],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        check=True,
        timeout=90,
    )
    paths = scheduler_paths
    db = paths["db_path"]
    db.parent.mkdir(parents=True, exist_ok=True)
    with (
        sqlite3.connect(next(sandbox.rglob("engine.sqlite3"))) as original,
        sqlite3.connect(db) as conn,
    ):
        original.backup(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 22
        old = conn.execute("SELECT run_id FROM scheduler_runs").fetchone()[0]
        before = conn.execute("SELECT * FROM scheduler_usage_attempt_facts").fetchall()
        counters = conn.execute("SELECT * FROM scheduler_usage_observations").fetchall()
    legacy = scheduler_usage(old, **paths)
    assert legacy.direct.known_total_tokens == 165
    assert "codex_historical_v1" in legacy.direct.diagnostics

    def crash(statement):
        if "usage_revisions" in statement:
            raise RuntimeError("crash")

    with pytest.raises(RuntimeError, match="crash"):
        SqliteSchedulerStore(db, migration_fault_hook=crash)
    with sqlite3.connect(db) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 22
    store = SqliteSchedulerStore(db)
    assert scheduler_usage(old, **paths) == legacy
    with store.begin_read() as conn:
        assert [
            tuple(r) for r in conn.execute("SELECT * FROM scheduler_usage_attempt_facts")
        ] == before
        assert [
            tuple(r) for r in conn.execute("SELECT * FROM scheduler_usage_observations")
        ] == counters
        assert (
            conn.execute("SELECT count(*) FROM scheduler_codex_usage_boundaries").fetchone()[0] == 0
        )
        assert (
            conn.execute(
                "SELECT count(DISTINCT session_key) FROM scheduler_codex_usage_identities"
            ).fetchone()[0]
            == 2
        )
    for role, suffix in (("implementer", "cc"), ("reviewer", "dd")):
        if reuse not in (role, "both"):
            monkeypatch.setenv(
                f"FAKE_CODEX_{role.upper()}_SESSION_ID",
                "019def00-0000-0000-0000-0000000000" + suffix,
            )
    new, _ = _complete_codex(git_repo, paths, monkeypatch, implementer_usage=[A], review_usage=[B])
    _forbid_sources(monkeypatch)
    assert scheduler_usage(old, **paths) == legacy
    assert _backfill(paths, run_id=old, check=True).statistically_ready
    direct = scheduler_usage(new, **paths).direct
    assert direct.known_total_tokens == expected
    assert direct.coverage == (
        "complete" if not reuse else "unknown" if reuse == "both" else "partial"
    )
    assert ("codex_unverified_origin" in direct.diagnostics) == bool(reuse)
    assert "019def00-" not in direct.model_dump_json()
    start, end = _window(db)
    data = DashboardHttpDispatcher(default_http_service_factories(**paths)).dispatch(
        "dashboard.token-usage", {"fromUtc": start, "toUtc": end, "timeZone": "UTC"}
    )
    assert data["source"]["knownTotalTokens"] == expected
    assert data["source"]["coverage"] == ("unknown" if expected is None else "partial")
    assert "codex_historical_excluded" in data["source"]["diagnostics"]


@pytest.mark.parametrize("reuse", [False, True])
def test_d04_sequence_zero_and_independent_roles(git_repo, scheduler_paths, monkeypatch, reuse):
    for role, first, second in (("IMPLEMENTER", "aa", "cc"), ("REVIEWER", "bb", "dd")):
        prefix = "019def00-0000-0000-0000-0000000000"
        monkeypatch.setenv(
            f"FAKE_CODEX_{role}_SESSION_ID_SEQUENCE_JSON",
            json.dumps([prefix + first, None, prefix + (first if reuse else second)]),
        )
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "delta.txt")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,success,success")
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings,no_findings")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([A, A, B]))
    monkeypatch.setenv("FAKE_CODEX_REVIEW_USAGE_SEQUENCE_JSON", json.dumps([A, B, C]))
    seq, ids = _run_sequence(git_repo, scheduler_paths)
    report = scheduler_sequence_usage(seq, **scheduler_paths)
    assert report.sequence.known_total_tokens == (260 if reuse else 630)
    if reuse:
        assert report.sequence.coverage == "partial"
        assert "codex_unverified_origin" in report.sequence.diagnostics
        assert scheduler_usage(ids[1], **scheduler_paths).direct.known_total_tokens is None
        # Reverse publication on the same ledger. The first phase arriving
        # late must also invalidate the second bootstrap outside its lineage.
        from ai_dev_loop.scheduler.infrastructure.codex_usage import publish, selected

        store = SqliteSchedulerStore(scheduler_paths["db_path"])
        with store.begin_immediate() as conn:
            boundaries = [
                selected(conn, row[0])[0]
                for row in conn.execute(
                    """SELECT a.attempt_id FROM scheduler_attempts a
                   JOIN scheduler_codex_usage_active USING(attempt_id) ORDER BY a.rowid DESC"""
                )
            ]
            for table in (
                "codex_usage_active",
                "codex_usage_revisions",
                "codex_usage_boundaries",
                "codex_usage_identities",
            ):
                conn.execute("DELETE FROM scheduler_" + table)
            for boundary in boundaries:
                publish(conn, boundary)
        assert scheduler_sequence_usage(seq, **scheduler_paths) == report
    assert set(report.sequence.run_ids) == set(ids)
    assert (
        next(b for b in report.sequence.breakdowns if b.stage == "correction").known_total_tokens
        == 0
    )
    cli = CliRunner().invoke(app, ["scheduler", "sequence", "usage", seq, "--output", "json"])
    assert json.loads(cli.stdout) == report.model_dump(mode="json")


def test_d02_failure_gap_does_not_transfer_cost(git_repo, scheduler_paths, monkeypatch):
    paths = scheduler_paths
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "gap.txt")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,fail,success,success")
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,findings,no_findings")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([A, None, B, C]))
    run = _submit(git_repo, paths)
    start_run(run, db_path=paths["db_path"])
    tick = _tick(git_repo, paths)
    assert _drive_until_blocked(tick, run).block_reason_kind == "codex_implementer_failure"
    retry = ImplementerRetryService(tick.store, tick.artifacts, now_factory=lambda: NOW).retry(
        run, force=True
    )
    _run_until(tick, retry.run_id, "completed", limit=160)
    report = scheduler_usage(retry.run_id, **paths)
    assert report.direct.known_total_tokens == 50
    assert report.recovery_lineage.known_total_tokens == 150
    assert report.direct.coverage == "partial"
    assert "codex_boundary_gap" in report.direct.diagnostics


@pytest.mark.parametrize("zeros", [1, 2, 3])
def test_d04_deadline_cli_and_http_in_memory(isolated_xdg, monkeypatch, zeros):
    """Exercise the HTTP handler including routing and envelopes without binding a socket."""
    import io
    from types import SimpleNamespace

    from tests.integration.test_phase29_1_token_queries import FROM, SCOPE_MESSAGE, TO

    from ai_dev_loop.dashboard.adapters.http import DashboardRequestHandler
    from ai_dev_loop.dashboard.application import token_usage

    request = json.dumps(
        {
            "operation": "dashboard.token-usage",
            "parameters": {"fromUtc": FROM, "toUtc": TO, "timeZone": "UTC"},
        }
    ).encode()
    wire = (
        f"POST /api/dashboard/read HTTP/1.1\r\nHost: 127.0.0.1:8123\r\nOrigin: http://127.0.0.1:8123\r\nContent-Type: application/json\r\nContent-Length: {len(request)}\r\n\r\n"
    ).encode() + request
    response = bytearray()
    transport = SimpleNamespace(
        makefile=lambda *_: io.BufferedReader(io.BytesIO(wire)),
        settimeout=lambda _: None,
        sendall=response.extend,
    )
    server = SimpleNamespace(
        dispatcher=DashboardHttpDispatcher(),
        bound_port=8123,
        handler_deadline_seconds=5,
        socket_timeout_seconds=1,
        run_service=lambda work, **kwargs: work(),
    )
    for surface in ("http", "cli"):
        clock = iter([0.0] * zeros + [10.0])
        monkeypatch.setattr(token_usage, "_default_monotonic", clock.__next__)
        if surface == "http":
            DashboardRequestHandler(transport, ("127.0.0.1", 1), server)
            assert response.startswith(b"HTTP/1.1 400")
            payload = json.loads(response.split(b"\r\n\r\n")[1])
        else:
            result = CliRunner().invoke(
                app,
                [
                    "integration",
                    "dashboard",
                    "token-usage",
                    "--from",
                    FROM,
                    "--to",
                    TO,
                    "--time-zone",
                    "UTC",
                ],
            )
            assert result.exit_code == 2
            payload = json.loads(result.stdout)
        assert payload["data"] is None and not payload["ok"]
        assert payload["error"]["code"] == "INVALID_ARGUMENT"
        assert payload["error"]["message"] == SCOPE_MESSAGE


@pytest.mark.parametrize(
    "recovery", ["backfill_first", "reconcile_first", "missing", "partial", "unselected"]
)
def test_f03_modern_backfill_repairs_dependent_delta(
    git_repo, scheduler_paths, monkeypatch, tmp_path, recovery
):
    from ai_dev_loop.scheduler.application import usage_ingestion

    paths = scheduler_paths
    run, _ = _complete_codex(
        git_repo,
        paths,
        monkeypatch,
        implementer_usage=[[A, A], B],
        review_usage=[A, A],
        implementer_sequence="success,success",
        review_sequence="findings,no_findings",
    )
    store = SqliteSchedulerStore(paths["db_path"])
    artifacts = ProtectedArtifactStore(paths["artifact_root"])
    with store.begin_immediate() as conn:
        ids = [
            r[0]
            for r in conn.execute(
                "SELECT attempt_id FROM scheduler_attempts WHERE component='codex_implementer' ORDER BY rowid"
            )
        ]
        for table in (
            "codex_usage_active",
            "codex_usage_revisions",
            "codex_usage_boundaries",
            "usage_observations",
            "usage_attempt_facts",
        ):
            conn.execute("DELETE FROM scheduler_" + table)
        for attempt in conn.execute(
            "SELECT attempt_id FROM scheduler_attempts WHERE attempt_id<>?", (ids[0],)
        ).fetchall():
            settle_ingested_attempt_usage(store, artifacts, conn, attempt_id=attempt[0], now=NOW)

    if recovery == "unselected":
        with store.begin_immediate() as conn:
            settle_ingested_attempt_usage(store, artifacts, conn, attempt_id=ids[0], now=NOW)
            conn.execute("DELETE FROM scheduler_codex_usage_active WHERE attempt_id=?", (ids[0],))
        check = CliRunner().invoke(
            app, ["scheduler", "usage-backfill", "--run-id", run, "--check", "--output", "json"]
        )
        receipt = json.loads(check.stdout)
        assert not receipt["statistically_ready"]
        assert "codex_attribution_missing" in receipt["diagnostics"]
    elif recovery != "missing":
        with monkeypatch.context() as patch, store.begin_immediate() as conn:
            if recovery == "partial":
                load = usage_ingestion._load_published_observations
                patch.setattr(
                    usage_ingestion,
                    "_load_published_observations",
                    lambda **kwargs: (load(**kwargs)[0][:1], set()),
                )
                patch.setattr(
                    usage_ingestion, "_historical_codex_observations", lambda **kwargs: ([], False)
                )
            else:
                patch.setattr(store, "usage_write_fault", "insert_observation")
            settle_ingested_attempt_usage(store, artifacts, conn, attempt_id=ids[0], now=NOW)
            assert store.get_usage_attempt_fact(conn, ids[0])["settlement_status"] == (
                "debt" if recovery == "partial" else "pending"
            )
    if recovery == "reconcile_first":
        reconcile_unacknowledged_usage(store, artifacts, now=NOW)
        assert scheduler_usage(run, **paths).direct.known_total_tokens == 260

    def backfill():
        result = CliRunner().invoke(
            app, ["scheduler", "usage-backfill", "--run-id", run, "--apply", "--output", "json"]
        )
        assert result.exit_code == 0, (result.stderr, result.exception)
        assert json.loads(result.stdout)["statistically_ready"] is True

    backfill()
    report = scheduler_usage(run, **paths).direct
    assert report.known_total_tokens == 260
    assert report.coverage == "complete"
    assert next(b for b in report.breakdowns if b.stage == "correction").known_total_tokens == 60
    with store.begin_read() as conn:
        revisions = conn.execute("SELECT count(*) FROM scheduler_codex_usage_revisions").fetchone()[
            0
        ]
    reconcile_unacknowledged_usage(store, artifacts, now=NOW)
    backfill()
    restored = tmp_path / "restore.sqlite3"
    with store.begin_read() as conn, sqlite3.connect(restored) as copy:
        assert (
            conn.execute("SELECT count(*) FROM scheduler_codex_usage_revisions").fetchone()[0]
            == revisions
        )
        assert conn.execute("SELECT count(*) FROM scheduler_codex_usage_active").fetchone()[0] == 4
        assert conn.execute("SELECT count(*) FROM scheduler_usage_observations").fetchone()[0] == 5
        conn.backup(copy)
    _forbid_sources(monkeypatch)
    assert (
        scheduler_usage(run, db_path=restored, artifact_root=tmp_path / "absent").direct == report
    )


@pytest.mark.parametrize(
    "column",
    [
        "binding_sha256",
        "completion_fence_id",
        "source_digest",
        "revision",
        "boundary",
        "selection",
        "joint_binding",
        "ordinal",
        "closed",
        "native_payload",
        "normalized_payload",
        "diagnostic_codes",
    ],
)
def test_f04_f06_corrupt_committed_binding_fails_closed(
    git_repo, scheduler_paths, monkeypatch, column
):
    from ai_dev_loop.integration_api.errors import IntegrationApiError, IntegrationErrorCode

    paths = scheduler_paths
    run, _ = _complete_codex(git_repo, paths, monkeypatch, implementer_usage=[A], review_usage=[B])
    store = SqliteSchedulerStore(paths["db_path"])
    start, end = _window(paths["db_path"])
    with store.begin_immediate() as conn:
        attempt = conn.execute(
            "SELECT logical_attempt_id FROM scheduler_usage_observations WHERE role='implementer'"
        ).fetchone()[0]
        if column == "joint_binding":
            for table in ("scheduler_usage_observations", "scheduler_usage_attempt_facts"):
                conn.execute(
                    f"UPDATE {table} SET binding_sha256=? WHERE logical_attempt_id=?",
                    ("f" * 64, attempt),
                )
        elif column in {"ordinal", "closed"}:
            conn.execute(
                """UPDATE scheduler_codex_usage_boundaries
                   SET payload=json_set(payload, ?, json(?)) WHERE attempt_id=?""",
                ("$." + column, "2" if column == "ordinal" else "false", attempt),
            )
        elif column in {"native_payload", "normalized_payload", "diagnostic_codes"}:
            table = (
                "scheduler_usage_attempt_facts"
                if column == "diagnostic_codes"
                else "scheduler_usage_observations"
            )
            original = conn.execute(
                f"SELECT {column} FROM {table} WHERE logical_attempt_id=?", (attempt,)
            ).fetchone()[0]
            update = f"UPDATE {table} SET {column}=? WHERE logical_attempt_id=?"
            conn.execute(update, ("[]" if column == "normalized_payload" else "{", attempt))
        elif column == "boundary":
            conn.execute(
                "UPDATE scheduler_codex_usage_boundaries SET payload='{' WHERE attempt_id=?",
                (attempt,),
            )
        elif column == "selection":
            conn.execute(
                """UPDATE scheduler_codex_usage_active SET revision_id=(
                       SELECT revision_id FROM scheduler_codex_usage_active WHERE attempt_id<>?
                   ) WHERE attempt_id=?""",
                (attempt, attempt),
            )
        elif column == "revision":
            conn.execute(
                """UPDATE scheduler_codex_usage_revisions SET payload='{}'
                WHERE revision_id=(SELECT revision_id FROM scheduler_codex_usage_active WHERE attempt_id=?)""",
                (attempt,),
            )
        else:
            conn.execute(
                f"UPDATE scheduler_usage_observations SET {column}=? WHERE logical_attempt_id=?",
                ("f" * 64, attempt),
            )
    damaged_selection = column in {
        "revision",
        "boundary",
        "selection",
        "ordinal",
        "closed",
        "native_payload",
        "normalized_payload",
        "diagnostic_codes",
    }
    for replay in (False,) if damaged_selection else (False, True):
        if replay:
            with store.begin_immediate() as conn:
                settle_ingested_attempt_usage(
                    store,
                    ProtectedArtifactStore(paths["artifact_root"]),
                    conn,
                    attempt_id=attempt,
                    now=NOW,
                )
                assert (
                    store.get_usage_attempt_fact(conn, attempt)["settlement_status"] == "conflict"
                )
        with monkeypatch.context() as patch:
            _forbid_sources(patch)

            def forbid(*args, **kwargs):
                raise AssertionError("backfill check opened an artifact")

            patch.setattr(
                "ai_dev_loop.scheduler.application.usage_backfill.authenticate_process_attempt",
                forbid,
            )
            with store.begin_read() as conn:
                before = list(conn.iterdump())
            cli = CliRunner().invoke(app, ["scheduler", "usage", run, "--output", "json"])
            assert cli.exit_code != 0 and "usage statistics" in cli.stderr
            with pytest.raises(IntegrationApiError) as api:
                default_run_read_service(**paths).inspect_run(run)
            assert api.value.code is IntegrationErrorCode.DATA_INTEGRITY
            with pytest.raises(IntegrationApiError) as dashboard:
                DashboardHttpDispatcher(default_http_service_factories(**paths)).dispatch(
                    "dashboard.token-usage", {"fromUtc": start, "toUtc": end, "timeZone": "UTC"}
                )
            assert dashboard.value.code is IntegrationErrorCode.DATA_INTEGRITY
            with pytest.raises(SchedulerEngineError, match="usage statistics") as check:
                _backfill(paths, run_id=run, check=True)
            assert check.value.kind == SchedulerEngineErrorKind.CORRUPTION
            receipt = CliRunner().invoke(
                app, ["scheduler", "usage-backfill", "--run-id", run, "--check", "--output", "json"]
            )
            _assert_f06_cli_corruption(receipt)
            with store.begin_read() as conn:
                assert list(conn.iterdump()) == before

    if damaged_selection:
        # Re-enable authenticated artifact access for apply and resume.
        job = _assert_f06_backfill_candidate_rejected(paths, store, run, attempt)
        if column in {"native_payload", "normalized_payload", "diagnostic_codes"}:
            with store.begin_immediate() as conn:
                conn.execute(update, (original, attempt))
            assert _backfill(paths, resume_job_id=job).statistically_ready
            assert scheduler_usage(run, **paths).direct.known_total_tokens == 260


def _assert_f06_cli_corruption(result):
    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert result.stderr.strip() == "usage statistics payload is invalid"
    assert not result.stdout


def _assert_f06_backfill_candidate_rejected(paths, store, run, attempt):
    def accounting():
        with store.begin_read() as conn:
            return [line for line in conn.iterdump() if "scheduler_usage_backfill_" not in line]

    def pending_job():
        with store.begin_read() as conn:
            row = conn.execute(
                """SELECT j.job_id,j.status,j.high_water,i.ordinal,i.status
                   FROM scheduler_usage_backfill_jobs j
                   JOIN scheduler_usage_backfill_items i USING(job_id)
                   WHERE i.attempt_id=? ORDER BY j.rowid DESC LIMIT 1""",
                (attempt,),
            ).fetchone()
            job, status, water, ordinal, item = row
            assert (status, water, item) == ("running", ordinal, "pending")
            assert all(
                state == ("materialized" if index < ordinal else "pending")
                for index, state in conn.execute(
                    "SELECT ordinal,status FROM scheduler_usage_backfill_items WHERE job_id=?",
                    (job,),
                )
            )
            return job

    before = accounting()
    runner = CliRunner()
    apply = runner.invoke(
        app, ["scheduler", "usage-backfill", "--run-id", run, "--apply", "--output", "json"]
    )
    job = pending_job()
    assert accounting() == before
    resume = runner.invoke(
        app, ["scheduler", "usage-backfill", "--resume", job, "--output", "json"]
    )
    assert pending_job() == job
    assert accounting() == before
    _assert_f06_cli_corruption(apply)
    _assert_f06_cli_corruption(resume)

    with pytest.raises(SchedulerEngineError) as start:
        _backfill(paths, run_id=run, apply=True)
    assert start.value.kind is SchedulerEngineErrorKind.CORRUPTION
    second_job = pending_job()
    assert second_job != job
    with pytest.raises(SchedulerEngineError) as retry:
        _backfill(paths, resume_job_id=second_job)
    assert retry.value.kind is SchedulerEngineErrorKind.CORRUPTION
    assert pending_job() == second_job
    assert accounting() == before
    return second_job


def test_f06_backfill_cannot_reselect_a_damaged_revision(git_repo, scheduler_paths, monkeypatch):
    paths = scheduler_paths
    run, _ = _complete_codex(git_repo, paths, monkeypatch, implementer_usage=[A], review_usage=[B])
    store = SqliteSchedulerStore(paths["db_path"])
    with store.begin_immediate() as conn:
        attempt, revision = conn.execute(
            """SELECT a.attempt_id,s.revision_id FROM scheduler_attempts a
               JOIN scheduler_codex_usage_active s USING(attempt_id)
               ORDER BY a.created_at DESC,a.attempt_id DESC LIMIT 1"""
        ).fetchone()
        conn.execute("DELETE FROM scheduler_codex_usage_active WHERE attempt_id=?", (attempt,))
        conn.execute(
            "UPDATE scheduler_codex_usage_revisions SET payload='{}' WHERE revision_id=?",
            (revision,),
        )
    assert not _backfill(paths, run_id=run, check=True).statistically_ready
    _assert_f06_backfill_candidate_rejected(paths, store, run, attempt)


def test_f06_verified_unknown_remains_ready_without_reading_sources(
    git_repo, scheduler_paths, monkeypatch
):
    paths = scheduler_paths
    run, _ = _complete_codex(
        git_repo, paths, monkeypatch, implementer_usage=[None], review_usage=[None]
    )
    _forbid_sources(monkeypatch)
    assert scheduler_usage(run, **paths).direct.coverage == "unknown"
    report = _backfill(paths, run_id=run, check=True)
    assert report.statistically_ready
    assert report.unknown == 2
    assert report.known == 0


@pytest.mark.parametrize(
    ("stream", "deltas", "total", "coverage"),
    [("STDERR", [100, 60, 50], 420, "complete"), ("STDOUT", [100, 60, None], 370, "partial")],
)
def test_only_stdout_truncation_breaks_reviewer_continuity(
    git_repo, scheduler_paths, monkeypatch, stream, deltas, total, coverage
):
    from tests.integration.test_phase30_2_database_statistics import _dashboard

    paths = scheduler_paths
    monkeypatch.setenv(f"FAKE_CODEX_REVIEW_NOISY_{stream}_INDEX", "1")
    run, _ = _complete_codex(
        git_repo,
        paths,
        monkeypatch,
        implementer_usage=[A, B, C],
        review_usage=[A, B, C],
        implementer_sequence="success,success,success",
        review_sequence="findings,findings,no_findings",
    )
    store = SqliteSchedulerStore(paths["db_path"])
    artifacts = ProtectedArtifactStore(paths["artifact_root"])
    meta = json.loads(
        next(paths["artifact_root"].glob("**/codex/reviews/02.*.metadata.json")).read_text()
    )
    assert meta["stderr_truncated"] is (stream == "STDERR")
    assert meta["stdout_truncated"] is (stream == "STDOUT")

    def check_deltas():
        with store.begin_read() as conn:
            rows = conn.execute(
                """SELECT a.attempt_id,s.revision_id,
                          json_extract(r.payload,'$.contribution.normalized.total_tokens')
                   FROM scheduler_attempts a JOIN scheduler_codex_usage_active s USING(attempt_id)
                   JOIN scheduler_codex_usage_revisions r USING(revision_id)
                   WHERE a.component='codex' ORDER BY a.rowid"""
            ).fetchall()
        assert [row[2] for row in rows] == deltas
        return {row[0]: row[1] for row in rows}

    original = check_deltas()
    with store.begin_immediate() as conn:
        for attempt in original:
            settle_ingested_attempt_usage(store, artifacts, conn, attempt_id=attempt, now=NOW)
    assert check_deltas() == original
    _backfill(paths, run_id=run, apply=True)
    assert check_deltas() == original
    runner = CliRunner()
    cli = json.loads(runner.invoke(app, ["scheduler", "usage", run, "--output", "json"]).stdout)
    api = json.loads(runner.invoke(app, ["integration", "run", "inspect", run]).stdout)["data"]
    dashboard = _dashboard(paths, run, *_window(paths["db_path"]))
    assert cli["direct"]["known_total_tokens"] == total
    assert api["tokenUsage"]["direct"]["knownTotalTokens"] == total
    assert dashboard["source"]["knownTotalTokens"] == total
    assert scheduler_usage(run, **paths).direct.coverage == coverage


def test_stderr_only_truncation_preserves_implementer_usage(git_repo, scheduler_paths, monkeypatch):
    paths = scheduler_paths
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_NOISY_STDERR_INDEX", "0")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "delta.txt")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_USAGE_SEQUENCE_JSON", json.dumps([A]))
    run = _submit(git_repo, paths)
    start_run(run, db_path=paths["db_path"])
    tick = _tick(git_repo, paths)
    blocked = _drive_until_blocked(tick, run)
    assert blocked.block_reason_kind == "codex_implementer_output_incomplete"
    report = scheduler_usage(run, **paths).direct
    assert report.known_total_tokens == 100
    assert report.coverage == "complete"


def test_corrupt_predecessor_keeps_next_review_retryable(git_repo, scheduler_paths, monkeypatch):
    paths = scheduler_paths
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_EDIT_PATH", "delta.txt")
    monkeypatch.setenv("FAKE_CODEX_IMPLEMENTER_SEQUENCE", "success,success")
    monkeypatch.setenv("FAKE_CODEX_REVIEW_SEQUENCE", "findings,no_findings")
    for role in ("IMPLEMENTER", "REVIEW"):
        monkeypatch.setenv(f"FAKE_CODEX_{role}_USAGE_SEQUENCE_JSON", json.dumps([A, B]))
    run = _submit(git_repo, paths)
    start_run(run, db_path=paths["db_path"])
    tick = _tick(git_repo, paths)
    for _ in range(60):
        tick.run_once()
        with tick.store.begin_read() as conn:
            first = conn.execute(
                """SELECT boundary_id,payload FROM scheduler_codex_usage_boundaries
                   WHERE json_extract(payload,'$.role')='reviewer'"""
            ).fetchone()
        if first:
            break
    assert first
    with tick.store.begin_immediate() as conn:
        conn.execute(
            """UPDATE scheduler_codex_usage_boundaries
               SET payload=json_set(payload,'$.closed',json('false')) WHERE boundary_id=?""",
            (first[0],),
        )
    _run_until(tick, run, "completed")
    tick.run_once()
    with tick.store.begin_immediate() as conn:
        attempt = conn.execute(
            "SELECT attempt_id FROM scheduler_attempts WHERE component='codex' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()[0]
        fact = tick.store.get_usage_attempt_fact(conn, attempt)
        assert fact["settlement_status"] == fact["acknowledgement"] == "pending"
        assert "usage_statistics_write_failed" in json.loads(fact["diagnostic_codes"])
        assert not conn.execute(
            "SELECT 1 FROM scheduler_codex_usage_active WHERE attempt_id=?", (attempt,)
        ).fetchone()
        conn.execute(
            "UPDATE scheduler_codex_usage_boundaries SET payload=? WHERE boundary_id=?",
            (first[1], first[0]),
        )
    for _ in range(2):
        tick.run_once()
        assert scheduler_usage(run, **paths).direct.known_total_tokens == 320
    with tick.store.begin_read() as conn:
        assert tick.store.get_usage_attempt_fact(conn, attempt)["settlement_status"] == "settled"
        assert (
            conn.execute(
                "SELECT count(*) FROM scheduler_attempts WHERE component='codex'"
            ).fetchone()[0]
            == 2
        )
